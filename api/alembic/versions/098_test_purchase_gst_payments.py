"""Restricted payments on linked test GST service purchases."""
from alembic import op

revision = "098_test_purchase_gst_payments"
down_revision = "097_test_cash_after_opening"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        do $$ declare relation_name text; begin
            foreach relation_name in array array['test_purchase_gst_links','service_gl_policy_test_allowlist',
                'companies','purchases','purchase_payments','account_transactions','cash_gl_mappings',
                'gl_vouchers','gl_lines','posting_requests','stock_movements'] loop
                if row_security_active(('public.' || relation_name)::regclass) then
                    raise exception 'Migration owner cannot safely inspect %', relation_name;
                end if;
            end loop;
        end $$;
        create table public.test_purchase_gst_payment_allowlist (
            company_id uuid primary key references public.companies(id),
            reason text not null check(length(trim(reason)) between 1 and 500)
        );
        revoke all on public.test_purchase_gst_payment_allowlist from public,tenali_runtime;
        create table public.test_purchase_gst_payment_links (
            company_id uuid not null references public.companies(id),
            payment_id uuid not null references public.purchase_payments(id),
            transaction_id uuid not null references public.account_transactions(id),
            primary key(company_id,payment_id),
            unique(company_id,transaction_id)
        );
        alter table public.test_purchase_gst_payment_links enable row level security;
        create policy test_purchase_gst_payment_scope on public.test_purchase_gst_payment_links
            to tenali_runtime using(company_id=public.tenali_current_company())
            with check(company_id=public.tenali_current_company());
        revoke all on public.test_purchase_gst_payment_links from public,tenali_runtime;
        grant select,insert on public.test_purchase_gst_payment_links to tenali_runtime;

        create function public.test_purchase_gst_payment_authorized(tenant uuid) returns boolean
        language sql stable security definer set search_path=pg_catalog,public,pg_temp as $$
            select tenant=public.tenali_current_company()
               and exists(select 1 from public.test_purchase_gst_payment_allowlist where company_id=tenant)
               and exists(select 1 from public.service_gl_policy_test_allowlist where company_id=tenant)
               and exists(select 1 from public.companies where id=tenant and cash_gl_active)
        $$;
        revoke all on function public.test_purchase_gst_payment_authorized(uuid) from public;
        grant execute on function public.test_purchase_gst_payment_authorized(uuid) to tenali_runtime;

        create function public.test_purchase_gst_payment_link_guard() returns trigger
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        begin
            if TG_OP<>'INSERT' then
                raise exception 'Test purchase GST payment links are immutable' using errcode='23514';
            end if;
            if current_setting('transaction_isolation')<>'read committed'
               or public.test_purchase_gst_payment_authorized(NEW.company_id) is distinct from true then
                raise exception 'Test purchase GST payment is not authorized' using errcode='42501';
            end if;
            perform pg_advisory_xact_lock(hashtextextended('gl-period:' || NEW.company_id::text,0));
            return NEW;
        end $$;
        create trigger test_purchase_gst_payment_link_guard before insert or update or delete
            on public.test_purchase_gst_payment_links for each row
            execute function public.test_purchase_gst_payment_link_guard();

        create or replace function public.test_purchase_gst_immutable() returns trigger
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
                   and not exists(select 1 from public.purchase_payments p
                       left join public.account_transactions t
                         on t.company_id=p.company_id and t.id=p.reversed_by_transaction_id
                       where p.company_id=OLD.company_id and p.purchase_id=OLD.id
                         and (p.reversed_at is null or t.id is null or t.transaction_date>NEW.cancelled_at))
                   and NEW.cancelled_at>=OLD.purchase_date and nullif(btrim(NEW.cancellation_reason),'') is not null
                   and (to_jsonb(NEW)-array['status','cancelled_at','cancellation_reason']) =
                       (to_jsonb(OLD)-array['status','cancelled_at','cancellation_reason'])
                   and exists(select 1 from public.test_purchase_gst_links l join public.gl_vouchers v
                       on v.company_id=l.company_id and v.reversal_of=l.voucher_id
                       where l.company_id=OLD.company_id and l.purchase_id=OLD.id and v.posted
                         and v.source_type='test_purchase_gst_cancellation' and v.source_id=OLD.id::text
                         and v.voucher_date=NEW.cancelled_at) then return NEW; end if;
                if TG_OP='UPDATE' and OLD.status='POSTED' and NEW.status='POSTED'
                   and current_setting('transaction_isolation')='read committed'
                   and public.test_purchase_gst_payment_authorized(OLD.company_id)
                   and (to_jsonb(NEW)-array['amount_paid','payment_status']) =
                       (to_jsonb(OLD)-array['amount_paid','payment_status']) then return NEW; end if;
                raise exception 'Test GST purchases require linked payments or unpaid cancellation' using errcode='23514';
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

        create or replace function public.test_purchase_gst_related_guard() returns trigger
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        declare item record; tenant uuid; target uuid; permitted boolean;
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
                    elsif item.data->>'source_type'='reversal' then
                        select p.purchase_id into target from public.account_transactions t
                            join public.purchase_payments p on p.company_id=t.company_id and p.id=t.source_id
                            where t.company_id=tenant and t.id=nullif(item.data->>'reversal_of_transaction_id','')::uuid
                              and t.source_type='purchase_payment';
                    end if;
                end if;
                if target is not null then
                    perform 1 from public.purchases where company_id=tenant and id=target for update;
                    if exists(select 1 from public.test_purchase_gst_links
                              where company_id=tenant and purchase_id=target) then
                        permitted := current_setting('transaction_isolation')='read committed'
                            and public.test_purchase_gst_payment_authorized(tenant)
                            and exists(select 1 from public.purchases
                                where company_id=tenant and id=target and status='POSTED')
                            and ((TG_TABLE_NAME='purchase_payments' and TG_OP='INSERT')
                              or (TG_TABLE_NAME='purchase_payments' and TG_OP='UPDATE'
                                  and to_jsonb(OLD)->>'reversed_at' is null
                                  and to_jsonb(OLD)->>'reversed_by_transaction_id' is null
                                  and to_jsonb(NEW)->>'reversed_at' is not null
                                  and to_jsonb(NEW)->>'reversed_by_transaction_id' is not null
                                  and (to_jsonb(NEW)-array['reversed_at','reversed_by_transaction_id'])=
                                      (to_jsonb(OLD)-array['reversed_at','reversed_by_transaction_id']))
                              or (TG_TABLE_NAME='account_transactions' and TG_OP='INSERT'
                                  and item.data->>'source_type' in ('purchase_payment','reversal'))
                              or (TG_TABLE_NAME='account_transactions' and TG_OP='UPDATE'
                                  and item.data->>'source_type' in ('purchase_payment','reversal')
                                  and to_jsonb(OLD)->>'cash_gl_voucher_id' is null
                                  and to_jsonb(NEW)->>'cash_gl_voucher_id' is not null
                                  and (to_jsonb(NEW)-'cash_gl_voucher_id')=(to_jsonb(OLD)-'cash_gl_voucher_id')));
                        if permitted is distinct from true then
                            raise exception 'Test GST purchase payments require linked posting or refund; stock is unsupported'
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
                    raise exception 'A ledger-posted transaction cannot be modified; reverse it instead' using errcode='23514';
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
               and current_setting('transaction_isolation')='read committed'
               and exists(select 1 from purchase_payments p
                   join purchases i on i.company_id=p.company_id and i.id=p.purchase_id
                   where p.company_id=new.company_id and p.id=new.source_id
                     and ((i.purchase_gl_voucher_id is not null and purchase_payment_gl_authorized(new.company_id))
                       or (public.test_purchase_gst_payment_authorized(new.company_id)
                           and exists(select 1 from public.test_purchase_gst_links l
                               where l.company_id=i.company_id and l.purchase_id=i.id)))
                     and p.amount=new.amount and p.payment_date=new.transaction_date
                     and new.to_account_id is null and new.from_account_id=p.account_id) then return new; end if;
            if new.source_type='reversal' and new.reversal_of_transaction_id is not null then
                select * into original from account_transactions
                    where company_id=new.company_id and id=new.reversal_of_transaction_id for share;
                if new.transaction_date>current_date and (
                    exists(select 1 from public.test_gst_collection_links l
                        where l.company_id=original.company_id and l.transaction_id=original.id)
                    or exists(select 1 from public.test_purchase_gst_payment_links l
                        where l.company_id=original.company_id and l.transaction_id=original.id)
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
                           and current_setting('transaction_isolation')='read committed'
                           and ((purchase_payment_gl_authorized(new.company_id)
                               and exists(select 1 from purchase_payment_gl_links l
                                   where l.company_id=original.company_id and l.payment_id=original.source_id
                                     and l.transaction_id=original.id))
                             or (public.test_purchase_gst_payment_authorized(new.company_id)
                               and exists(select 1 from public.test_purchase_gst_payment_links l
                                   where l.company_id=original.company_id and l.payment_id=original.source_id
                                     and l.transaction_id=original.id)))))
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
        create function public.test_purchase_gst_payment_assert_purchase(tenant uuid, purchase uuid) returns void
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        declare p public.purchases%rowtype; payable uuid; paid numeric; expected_status text;
        begin
            select i.* into p from public.purchases i
                join public.test_purchase_gst_links l on l.company_id=i.company_id and l.purchase_id=i.id
                where i.company_id=tenant and i.id=purchase;
            if not found then return; end if;
            select payable_account_id into payable from public.test_purchase_gst_links
                where company_id=tenant and purchase_id=purchase;
            if exists(
                select 1 from public.purchase_payments x
                left join public.test_purchase_gst_payment_links link
                    on link.company_id=x.company_id and link.payment_id=x.id
                left join public.account_transactions t on t.company_id=link.company_id and t.id=link.transaction_id
                left join public.cash_gl_mappings m on m.company_id=x.company_id and m.account_id=x.account_id
                left join public.gl_vouchers v on v.company_id=t.company_id and v.id=t.cash_gl_voucher_id
                left join public.account_transactions rev on rev.company_id=x.company_id
                    and rev.id=x.reversed_by_transaction_id
                left join public.gl_vouchers rv on rv.company_id=rev.company_id and rv.id=rev.cash_gl_voucher_id
                where x.company_id=tenant and x.purchase_id=p.id and (
                    link.payment_id is null or t.id is null or x.idempotency_key is null
                    or (select count(*) from public.account_transactions z where z.company_id=x.company_id
                        and z.source_type='purchase_payment' and z.source_id=x.id)<>1
                    or t.source_type is distinct from 'purchase_payment' or t.source_id is distinct from x.id
                    or t.reversal_of_transaction_id is not null or t.to_account_id is not null
                    or t.from_account_id is distinct from x.account_id or t.amount is distinct from x.amount
                    or t.transaction_date is distinct from x.payment_date or x.payment_date<p.purchase_date
                    or t.payment_mode is distinct from x.payment_mode or t.reference is distinct from x.reference
                    or ((x.reversed_at is null) is distinct from (x.reversed_by_transaction_id is null))
                    or (x.reversed_at is null and exists(select 1 from public.account_transactions z
                              where z.company_id=t.company_id and z.reversal_of_transaction_id=t.id))
                    or (x.reversed_at is not null and (rev.id is null
                        or rev.reversal_of_transaction_id is distinct from t.id
                        or rev.source_type is distinct from 'reversal' or rev.source_id is distinct from t.id
                        or rev.amount is distinct from t.amount or rev.from_account_id is distinct from t.to_account_id
                        or rev.to_account_id is distinct from t.from_account_id or rev.transaction_date<t.transaction_date
                        or rv.id is null or rv.posted is distinct from true or rv.reversal_of is distinct from v.id))
                    or (p.status='CANCELLED' and (x.payment_date>p.cancelled_at or rev.transaction_date>p.cancelled_at))
                    or v.id is null or v.posted is distinct from true or v.source_type is distinct from 'account_transaction'
                    or v.source_id is distinct from t.id::text or v.voucher_date is distinct from x.payment_date
                    or v.reversal_of is not null or m.ledger_account_id is null or m.ledger_account_id=payable
                    or (select count(*) from public.gl_lines l where l.company_id=v.company_id and l.voucher_id=v.id)<>2
                    or not exists(select 1 from public.gl_lines l where l.company_id=v.company_id and l.voucher_id=v.id
                        and l.account_id=m.ledger_account_id and l.credit=x.amount and l.debit=0)
                    or not exists(select 1 from public.gl_lines l where l.company_id=v.company_id and l.voucher_id=v.id
                        and l.account_id=payable and l.debit=x.amount and l.credit=0)
                    or not exists(select 1 from public.posting_requests q where q.company_id=x.company_id
                        and q.operation='purchase_payment:' || p.id::text and q.request_key=x.idempotency_key
                        and q.response->>'payment_id'=x.id::text and q.response->'purchase'->>'id'=p.id::text)
                )
            ) then
                raise exception 'Test GST purchase payment requires exact source, cash, voucher and retry evidence'
                    using errcode='23514';
            end if;
            select coalesce(sum(amount) filter (where reversed_at is null),0) into paid from public.purchase_payments
                where company_id=tenant and purchase_id=p.id;
            expected_status := case when paid=0 then 'UNPAID' when paid=p.total then 'PAID' else 'PARTIAL' end;
            if paid>p.total or p.amount_paid is distinct from paid or p.payment_status is distinct from expected_status
               or (p.status='CANCELLED' and paid<>0) or p.status not in ('POSTED','CANCELLED') then
                raise exception 'Test GST purchase payment totals must match linked payments' using errcode='23514';
            end if;
        end $$;
        revoke all on function public.test_purchase_gst_payment_assert_purchase(uuid,uuid) from public,tenali_runtime;

        create function public.test_purchase_gst_payment_verify_row() returns trigger
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        declare tenant uuid; purchase uuid; payment uuid;
        begin
            tenant:=NEW.company_id;
            if TG_TABLE_NAME='test_purchase_gst_payment_links' then
                payment:=NEW.payment_id;
            elsif TG_TABLE_NAME='purchase_payments' then
                payment:=NEW.id;
            elsif TG_TABLE_NAME='purchases' then
                purchase:=NEW.id;
            elsif TG_TABLE_NAME='account_transactions' then
                if NEW.source_type='purchase_payment' then payment:=NEW.source_id; end if;
                if NEW.source_type='reversal' then
                    select source_id into payment from public.account_transactions
                        where company_id=tenant and id=NEW.reversal_of_transaction_id
                          and source_type='purchase_payment';
                end if;
            end if;
            if payment is not null then
                select p.purchase_id into purchase from public.purchase_payments p
                    where p.company_id=tenant and p.id=payment;
            end if;
            if TG_TABLE_NAME='test_purchase_gst_payment_links' and not exists(
                select 1 from public.test_purchase_gst_links where company_id=tenant and purchase_id=purchase
            ) then raise exception 'Payment link requires its test GST purchase' using errcode='23514'; end if;
            if purchase is not null then
                perform public.test_purchase_gst_payment_assert_purchase(tenant,purchase);
            end if;
            return null;
        end $$;
        create constraint trigger test_purchase_gst_payment_verify_link after insert
            on public.test_purchase_gst_payment_links deferrable initially deferred
            for each row execute function public.test_purchase_gst_payment_verify_row();
        create constraint trigger test_purchase_gst_payment_verify_payment after insert or update
            on public.purchase_payments deferrable initially deferred
            for each row execute function public.test_purchase_gst_payment_verify_row();
        create constraint trigger test_purchase_gst_payment_verify_transaction after insert or update
            on public.account_transactions deferrable initially deferred
            for each row execute function public.test_purchase_gst_payment_verify_row();
        create constraint trigger test_purchase_gst_payment_verify_purchase after insert or update
            on public.purchases deferrable initially deferred
            for each row execute function public.test_purchase_gst_payment_verify_row();

        create function public.test_purchase_gst_payment_retry_guard() returns trigger
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        begin
            if exists(select 1 from public.test_purchase_gst_payment_links l
                where l.company_id=OLD.company_id and l.payment_id::text=OLD.response->>'payment_id'
                  and OLD.operation like 'purchase_payment:%') then
                raise exception 'Test GST purchase payment retry history is immutable' using errcode='23514';
            end if;
            if TG_OP='DELETE' then return OLD; end if;
            return NEW;
        end $$;
        create trigger test_purchase_gst_payment_retry_guard before update or delete on public.posting_requests
            for each row execute function public.test_purchase_gst_payment_retry_guard();
    """)


def downgrade():
    raise NotImplementedError("Test purchase GST payment evidence must be preserved")
