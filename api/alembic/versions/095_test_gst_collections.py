"""Allow guarded collections on test GST service invoices."""
from alembic import op

revision = "095_test_gst_collections"
down_revision = "094_test_gst_service"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        create table public.test_gst_collection_allowlist (
            company_id uuid primary key references public.companies(id),
            reason text not null check(length(trim(reason)) between 1 and 500)
        );
        revoke all on public.test_gst_collection_allowlist from public,tenali_runtime;

        create table public.test_gst_collection_links (
            company_id uuid not null references public.companies(id),
            payment_id uuid not null references public.receivable_payments(id),
            transaction_id uuid not null references public.account_transactions(id),
            primary key(company_id,payment_id),
            unique(company_id,transaction_id)
        );
        alter table public.test_gst_collection_links enable row level security;
        create policy test_gst_collection_scope on public.test_gst_collection_links to tenali_runtime
            using(company_id=public.tenali_current_company())
            with check(company_id=public.tenali_current_company());
        revoke all on public.test_gst_collection_links from public,tenali_runtime;
        grant select,insert on public.test_gst_collection_links to tenali_runtime;

        create function public.test_gst_collection_authorized(tenant uuid) returns boolean
        language sql stable security definer set search_path=pg_catalog,public,pg_temp as $$
            select tenant=public.tenali_current_company()
               and exists(select 1 from public.test_gst_collection_allowlist where company_id=tenant)
               and exists(select 1 from public.service_gl_policy_test_allowlist where company_id=tenant)
               and exists(select 1 from public.companies where id=tenant and cash_gl_active)
        $$;
        revoke all on function public.test_gst_collection_authorized(uuid) from public;
        grant execute on function public.test_gst_collection_authorized(uuid) to tenali_runtime;

        create function public.test_gst_collection_receivable_account(tenant uuid, invoice uuid) returns uuid
        language sql stable security definer set search_path=pg_catalog,public,pg_temp as $$
            select m.receivable_account_id
            from public.test_sales_gst_links l
            join public.sales_gst_mapping_reviews m on m.id=l.mapping_id and m.company_id=l.company_id
            where l.company_id=tenant and l.invoice_id=invoice
              and public.test_gst_collection_authorized(tenant)
        $$;
        revoke all on function public.test_gst_collection_receivable_account(uuid,uuid) from public;
        grant execute on function public.test_gst_collection_receivable_account(uuid,uuid) to tenali_runtime;

        create function public.test_gst_collection_link_guard() returns trigger
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        begin
            if TG_OP <> 'INSERT' then
                raise exception 'Test GST collection links are immutable' using errcode='23514';
            end if;
            if current_setting('transaction_isolation') <> 'read committed'
               or public.test_gst_collection_authorized(NEW.company_id) is distinct from true then
                raise exception 'Test GST collection is not authorized' using errcode='42501';
            end if;
            perform pg_advisory_xact_lock(hashtextextended('gl-period:' || NEW.company_id::text,0));
            return NEW;
        end $$;
        create trigger test_gst_collection_link_guard before insert or update or delete
            on public.test_gst_collection_links for each row
            execute function public.test_gst_collection_link_guard();

        create or replace function public.test_sales_gst_invoice_immutable() returns trigger
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        begin
            if exists(select 1 from public.test_sales_gst_links
                      where company_id=OLD.company_id and invoice_id=OLD.id) then
                if TG_OP='UPDATE' and OLD.status='POSTED' and NEW.status='CANCELLED'
                   and not exists(select 1 from public.receivables r join public.receivable_payments p
                       on p.company_id=r.company_id and p.receivable_id=r.id
                       left join public.account_transactions t
                         on t.company_id=p.company_id and t.id=p.reversed_by_transaction_id
                       where r.company_id=OLD.company_id and r.invoice_id=OLD.id
                         and (p.reversed_at is null or t.id is null or t.transaction_date>NEW.cancelled_at))
                   and (to_jsonb(NEW)-array['status','cancelled_at','cancellation_reason']) =
                       (to_jsonb(OLD)-array['status','cancelled_at','cancellation_reason'])
                   and exists(select 1 from public.test_sales_gst_links l join public.gl_vouchers v
                       on v.company_id=l.company_id and v.reversal_of=l.voucher_id
                       where l.company_id=OLD.company_id and l.invoice_id=OLD.id and v.posted
                         and v.source_type='test_sales_gst_cancellation' and v.source_id=OLD.id::text
                         and v.voucher_date=NEW.cancelled_at) then return NEW; end if;
                if TG_OP='UPDATE' and OLD.status='POSTED' and NEW.status='POSTED'
                   and current_setting('transaction_isolation')='read committed'
                   and public.test_gst_collection_authorized(OLD.company_id)
                   and (to_jsonb(NEW)-array['amount_received','collection_status']) =
                       (to_jsonb(OLD)-array['amount_received','collection_status'])
                   then return NEW; end if;
                raise exception 'Test GST invoice mutation requires linked collection or fully refunded cancellation'
                    using errcode='23514';
            end if;
            if TG_OP='DELETE' then return OLD; end if;
            return NEW;
        end $$;

        create or replace function public.test_sales_gst_related_guard() returns trigger
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        declare item record; target uuid; tenant uuid; allowed boolean;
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
                        allowed := current_setting('transaction_isolation')='read committed'
                            and public.test_gst_collection_authorized(tenant)
                            and exists(select 1 from public.invoices
                                where company_id=tenant and id=target and status='POSTED')
                            and ((TG_TABLE_NAME='receivable_payments' and TG_OP='INSERT')
                              or (TG_TABLE_NAME='receivable_payments' and TG_OP='UPDATE'
                                  and to_jsonb(OLD)->>'reversed_at' is null
                                  and to_jsonb(OLD)->>'reversed_by_transaction_id' is null
                                  and to_jsonb(NEW)->>'reversed_at' is not null
                                  and to_jsonb(NEW)->>'reversed_by_transaction_id' is not null
                                  and (to_jsonb(NEW)-array['reversed_at','reversed_by_transaction_id']) =
                                      (to_jsonb(OLD)-array['reversed_at','reversed_by_transaction_id']))
                              or (TG_TABLE_NAME='account_transactions' and TG_OP='INSERT'
                                  and item.data->>'source_type' in ('receivable_payment','reversal'))
                              or (TG_TABLE_NAME='account_transactions' and TG_OP='UPDATE'
                                  and item.data->>'source_type' in ('receivable_payment','reversal')
                                  and to_jsonb(OLD)->>'cash_gl_voucher_id' is null
                                  and to_jsonb(NEW)->>'cash_gl_voucher_id' is not null
                                  and (to_jsonb(NEW)-'cash_gl_voucher_id')=(to_jsonb(OLD)-'cash_gl_voucher_id'))
                              or (TG_TABLE_NAME='receivables' and TG_OP='UPDATE'
                                  and (to_jsonb(NEW)-array['amount_received','status','updated_at']) =
                                      (to_jsonb(OLD)-array['amount_received','status','updated_at'])));
                        if allowed is distinct from true then
                            raise exception 'Test GST payments require linked collection or refund; stock is unsupported'
                                using errcode='23514';
                        end if;
                    end if;
                end if;
            end loop;
            if TG_OP='DELETE' then return OLD; end if;
            return NEW;
        end $$;
    """)

    op.execute("""
        create or replace function public.cash_gl_source_guard() returns trigger language plpgsql as $$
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
                   (to_jsonb(new)-'cash_gl_voucher_id') is distinct from (to_jsonb(old)-'cash_gl_voucher_id') then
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
               and current_setting('transaction_isolation')='read committed'
               and exists(select 1 from receivable_payments p
                   join receivables r on r.company_id=p.company_id and r.id=p.receivable_id
                   join invoices i on i.company_id=r.company_id and i.id=r.invoice_id
                   where p.company_id=new.company_id and p.id=new.source_id
                     and ((i.sales_gl_voucher_id is not null and sales_collection_gl_authorized(new.company_id))
                       or (public.test_gst_collection_authorized(new.company_id)
                           and exists(select 1 from public.test_sales_gst_links l
                               where l.company_id=i.company_id and l.invoice_id=i.id)))
                     and p.amount=new.amount and p.payment_date=new.transaction_date
                     and new.from_account_id is null and new.to_account_id=p.account_id) then return new; end if;
            if new.source_type='purchase_payment' and new.reversal_of_transaction_id is null
               and purchase_payment_gl_authorized(new.company_id)
               and current_setting('transaction_isolation')='read committed'
               and exists(select 1 from purchase_payments p
                   join purchases i on i.company_id=p.company_id and i.id=p.purchase_id
                   where p.company_id=new.company_id and p.id=new.source_id and i.purchase_gl_voucher_id is not null
                     and p.amount=new.amount and p.payment_date=new.transaction_date
                     and new.to_account_id is null and new.from_account_id=p.account_id) then return new; end if;
            if new.source_type='reversal' and new.reversal_of_transaction_id is not null then
                select * into original from account_transactions
                    where company_id=new.company_id and id=new.reversal_of_transaction_id for share;
                if new.transaction_date>current_date and exists(
                    select 1 from public.test_gst_collection_links l
                    where l.company_id=original.company_id and l.transaction_id=original.id
                ) then
                    raise exception 'An actual test GST refund cannot be future dated' using errcode='23514';
                end if;
                if original.cash_gl_voucher_id is not null
                   and (original.source_type is null or (coalesce(borrowing_enabled,false)
                       and original.source_type='borrowing' and exists(
                           select 1 from borrowings b where b.company_id=original.company_id
                             and b.id=original.source_id and b.source_transaction_id=original.id
                       )) or (original.source_type='receivable_payment'
                           and current_setting('transaction_isolation')='read committed'
                           and ((sales_collection_gl_authorized(new.company_id)
                               and exists(select 1 from sales_collection_gl_links l
                                   where l.company_id=original.company_id and l.payment_id=original.source_id
                                     and l.transaction_id=original.id))
                             or (public.test_gst_collection_authorized(new.company_id)
                               and exists(select 1 from public.test_gst_collection_links l
                                   where l.company_id=original.company_id and l.payment_id=original.source_id
                                     and l.transaction_id=original.id))))
                       or (original.source_type='purchase_payment'
                           and purchase_payment_gl_authorized(new.company_id)
                           and current_setting('transaction_isolation')='read committed'
                           and exists(select 1 from purchase_payment_gl_links l
                               where l.company_id=original.company_id and l.payment_id=original.source_id
                                 and l.transaction_id=original.id)))
                   and original.reversal_of_transaction_id is null and new.source_id=original.id
                   and new.amount=original.amount
                   and new.from_account_id is not distinct from original.to_account_id
                   and new.to_account_id is not distinct from original.from_account_id
                   and new.transaction_date>=original.transaction_date then return new; end if;
                raise exception 'Unsupported cash transaction reversal while cash ledger is active' using errcode='23514';
            end if;
            raise exception 'This account transaction source is unsupported while cash ledger is active' using errcode='23514';
        end $$;
    """)

    op.execute("""
        create function public.test_gst_collection_assert_invoice(tenant uuid, invoice uuid) returns void
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        declare i public.invoices%rowtype; r public.receivables%rowtype;
                ar uuid; received numeric; expected_status text;
        begin
            select ii.* into i from public.invoices ii
              join public.test_sales_gst_links x on x.company_id=ii.company_id and x.invoice_id=ii.id
              where ii.company_id=tenant and ii.id=invoice;
            if not found then return; end if;
            select rr.* into r from public.receivables rr where rr.company_id=tenant and rr.invoice_id=i.id;
            if r.id is null or (select count(*) from public.receivables rr
                               where rr.company_id=tenant and rr.invoice_id=i.id)<>1
               or r.party_id is distinct from i.customer_party_id or r.amount_due is distinct from i.total then
                raise exception 'Test GST collection requires one matching receivable' using errcode='23514';
            end if;
            select m.receivable_account_id into ar from public.test_sales_gst_links x
              join public.sales_gst_mapping_reviews m on m.id=x.mapping_id and m.company_id=x.company_id
              where x.company_id=tenant and x.invoice_id=i.id;
            if ar is null then raise exception 'Test GST receivable mapping is missing' using errcode='23514'; end if;
            if exists(
                select 1 from public.receivable_payments p
                left join public.test_gst_collection_links x on x.company_id=p.company_id and x.payment_id=p.id
                left join public.account_transactions t on t.company_id=x.company_id and t.id=x.transaction_id
                left join public.cash_gl_mappings m on m.company_id=p.company_id and m.account_id=p.account_id
                left join public.gl_vouchers v on v.company_id=t.company_id and v.id=t.cash_gl_voucher_id
                left join public.account_transactions rev on rev.company_id=p.company_id
                    and rev.id=p.reversed_by_transaction_id
                left join public.gl_vouchers rv on rv.company_id=rev.company_id and rv.id=rev.cash_gl_voucher_id
                where p.company_id=tenant and p.receivable_id=r.id and (
                    x.payment_id is null or t.id is null or p.idempotency_key is null
                    or (select count(*) from public.account_transactions z
                        where z.company_id=p.company_id and z.source_type='receivable_payment' and z.source_id=p.id)<>1
                    or t.source_type is distinct from 'receivable_payment' or t.source_id is distinct from p.id
                    or t.reversal_of_transaction_id is not null or t.from_account_id is not null
                    or t.to_account_id is distinct from p.account_id or t.amount is distinct from p.amount
                    or t.transaction_date is distinct from p.payment_date or p.payment_date<i.invoice_date
                    or t.payment_mode is distinct from p.payment_mode or t.reference is distinct from p.reference
                    or v.id is null or v.posted is distinct from true
                    or v.source_type is distinct from 'account_transaction' or v.source_id is distinct from t.id::text
                    or v.voucher_date is distinct from p.payment_date or v.reversal_of is not null
                    or m.ledger_account_id is null or m.ledger_account_id=ar
                    or (select count(*) from public.gl_lines l
                        where l.company_id=v.company_id and l.voucher_id=v.id)<>2
                    or not exists(select 1 from public.gl_lines l where l.company_id=v.company_id and l.voucher_id=v.id
                        and l.account_id=m.ledger_account_id and l.debit=p.amount and l.credit=0)
                    or not exists(select 1 from public.gl_lines l where l.company_id=v.company_id and l.voucher_id=v.id
                        and l.account_id=ar and l.credit=p.amount and l.debit=0)
                    or not exists(select 1 from public.posting_requests q where q.company_id=p.company_id
                        and q.operation='receivable_collection:' || r.id::text and q.request_key=p.idempotency_key
                        and q.response->>'id'=p.id::text)
                    or ((p.reversed_at is null) is distinct from (p.reversed_by_transaction_id is null))
                    or (p.reversed_at is null and exists(select 1 from public.account_transactions z
                        where z.company_id=t.company_id and z.reversal_of_transaction_id=t.id))
                    or (p.reversed_at is not null and (rev.id is null
                        or rev.reversal_of_transaction_id is distinct from t.id
                        or rev.source_type is distinct from 'reversal' or rev.source_id is distinct from t.id
                        or rev.amount is distinct from t.amount or rev.from_account_id is distinct from t.to_account_id
                        or rev.to_account_id is distinct from t.from_account_id or rev.transaction_date<t.transaction_date
                        or rv.id is null or rv.posted is distinct from true or rv.reversal_of is distinct from v.id))
                    or (i.status='CANCELLED' and (p.payment_date>i.cancelled_at
                        or rev.transaction_date>i.cancelled_at))
                )
            ) then
                raise exception 'Test GST collection requires exact payment, transaction, voucher and retry evidence'
                    using errcode='23514';
            end if;
            select coalesce(sum(amount) filter (where reversed_at is null),0) into received from public.receivable_payments
              where company_id=tenant and receivable_id=r.id;
            expected_status := case when received=0 then 'UNPAID'
                                    when received=i.total then 'SETTLED' else 'PARTIAL' end;
            if received>i.total or r.amount_received is distinct from received or i.amount_received is distinct from received
               or (i.status='POSTED' and (r.status is distinct from expected_status
                   or i.collection_status is distinct from expected_status))
               or (i.status='CANCELLED' and (received<>0 or r.status<>'SETTLED'))
               or i.status not in ('POSTED','CANCELLED') then
                raise exception 'Test GST collection totals and status must match' using errcode='23514';
            end if;
        end $$;
        revoke all on function public.test_gst_collection_assert_invoice(uuid,uuid) from public,tenali_runtime;

        create function public.test_gst_collection_verify_row() returns trigger
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        declare tenant uuid; invoice uuid; payment uuid;
        begin
            tenant := NEW.company_id;
            if TG_TABLE_NAME='test_gst_collection_links' then
                payment := NEW.payment_id;
            elsif TG_TABLE_NAME='receivable_payments' then
                payment := NEW.id;
            elsif TG_TABLE_NAME='receivables' then
                invoice := NEW.invoice_id;
            elsif TG_TABLE_NAME='invoices' then
                invoice := NEW.id;
            elsif TG_TABLE_NAME='account_transactions' then
                if NEW.source_type='receivable_payment' then payment := NEW.source_id; end if;
                if NEW.source_type='reversal' then
                    select source_id into payment from public.account_transactions
                      where company_id=tenant and id=NEW.reversal_of_transaction_id
                        and source_type='receivable_payment';
                end if;
            end if;
            if payment is not null then
                select r.invoice_id into invoice from public.receivable_payments p
                  join public.receivables r on r.company_id=p.company_id and r.id=p.receivable_id
                  where p.company_id=tenant and p.id=payment;
            end if;
            if TG_TABLE_NAME='test_gst_collection_links' and not exists(
                select 1 from public.test_sales_gst_links where company_id=tenant and invoice_id=invoice
            ) then raise exception 'Test GST collection link requires its GST invoice' using errcode='23514'; end if;
            if invoice is not null then perform public.test_gst_collection_assert_invoice(tenant,invoice); end if;
            return null;
        end $$;
        create constraint trigger test_gst_collection_verify_link after insert on public.test_gst_collection_links
            deferrable initially deferred for each row execute function public.test_gst_collection_verify_row();
        create constraint trigger test_gst_collection_verify_payment after insert or update on public.receivable_payments
            deferrable initially deferred for each row execute function public.test_gst_collection_verify_row();
        create constraint trigger test_gst_collection_verify_receivable after insert or update on public.receivables
            deferrable initially deferred for each row execute function public.test_gst_collection_verify_row();
        create constraint trigger test_gst_collection_verify_transaction after insert or update on public.account_transactions
            deferrable initially deferred for each row execute function public.test_gst_collection_verify_row();
        create constraint trigger test_gst_collection_verify_invoice after insert or update on public.invoices
            deferrable initially deferred for each row execute function public.test_gst_collection_verify_row();

        create function public.test_gst_collection_retry_guard() returns trigger
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        begin
            if exists(select 1 from public.test_gst_collection_links l
                where l.company_id=OLD.company_id and l.payment_id::text=OLD.response->>'id'
                  and OLD.operation like 'receivable_collection:%') then
                raise exception 'Test GST collection retry history is immutable' using errcode='23514';
            end if;
            if TG_OP='DELETE' then return OLD; end if;
            return NEW;
        end $$;
        create trigger test_gst_collection_retry_guard before update or delete on public.posting_requests
            for each row execute function public.test_gst_collection_retry_guard();
    """)


def downgrade():
    raise NotImplementedError("Test GST collection evidence must not be discarded")
