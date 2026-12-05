"""Restricted payments for reviewed zero-tax service purchases."""
from alembic import op

revision = "084_purchase_gl_payments"
down_revision = "083_sales_gl_collections"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        create table purchase_payment_gl_test_allowlist (
            company_id uuid primary key references companies(id),
            reason text not null check(length(trim(reason)) between 1 and 500)
        );
        revoke all on purchase_payment_gl_test_allowlist from public,tenali_runtime;
        create table purchase_payment_gl_links (
            company_id uuid not null references companies(id),
            payment_id uuid not null references purchase_payments(id),
            transaction_id uuid not null references account_transactions(id),
            primary key(company_id,payment_id),
            unique(company_id,transaction_id)
        );
        alter table purchase_payment_gl_links enable row level security;
        create policy purchase_payment_scope on purchase_payment_gl_links to tenali_runtime
            using(company_id=tenali_current_company()) with check(company_id=tenali_current_company());
        grant select,insert on purchase_payment_gl_links to tenali_runtime;

        create function purchase_payment_gl_authorized(tenant uuid) returns boolean
            language sql stable security definer set search_path=pg_catalog,public,pg_temp as $$
                select tenant=public.tenali_current_company()
                  and exists(select 1 from public.purchase_payment_gl_test_allowlist where company_id=tenant)
                  and exists(select 1 from public.companies where id=tenant and cash_gl_active)
                  and exists(select 1 from public.purchase_gl_policies where company_id=tenant and active)
            $$;
        revoke all on function purchase_payment_gl_authorized(uuid) from public;
        grant execute on function purchase_payment_gl_authorized(uuid) to tenali_runtime;

        create function purchase_payment_gl_link_guard() returns trigger language plpgsql
            security definer set search_path=pg_catalog,public,pg_temp as $$
        begin
            if TG_OP <> 'INSERT' then raise exception 'Purchase payment links are immutable' using errcode='23514'; end if;
            if current_setting('transaction_isolation') <> 'read committed'
               or public.purchase_payment_gl_authorized(NEW.company_id) is distinct from true then
                raise exception 'Purchase payment GL requires an allowlisted test tenant and read committed isolation'
                    using errcode='23514';
            end if;
            perform pg_advisory_xact_lock(hashtextextended('gl-period:' || NEW.company_id::text,0));
            return NEW;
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
                                 and l.transaction_id=original.id))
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
        create trigger purchase_payment_gl_link_guard before insert or update or delete on purchase_payment_gl_links
            for each row execute function purchase_payment_gl_link_guard();

        create or replace function purchase_gl_related_guard() returns trigger language plpgsql
            set search_path=pg_catalog,public,pg_temp as $$
        declare item record; target uuid; tenant uuid; permitted boolean;
        begin
            for item in select * from (
                select case when TG_OP<>'INSERT' then to_jsonb(old) else null end as data
                union all select case when TG_OP<>'DELETE' then to_jsonb(new) else null end
            ) candidates where data is not null loop
                target:=null; tenant:=(item.data->>'company_id')::uuid;
                if TG_TABLE_NAME='purchase_payments' then
                    target:=nullif(item.data->>'purchase_id','')::uuid;
                elsif TG_TABLE_NAME='stock_movements' and item.data->>'reference_type' in ('purchase_receipt','purchase_cancellation') then
                    target:=nullif(item.data->>'reference_id','')::uuid;
                elsif item.data->>'source_type'='purchase' then
                    target:=nullif(item.data->>'source_id','')::uuid;
                elsif item.data->>'source_type'='purchase_payment' then
                    select purchase_id into target from purchase_payments
                        where company_id=tenant and id=nullif(item.data->>'source_id','')::uuid;
                elsif TG_TABLE_NAME='account_transactions' and item.data->>'source_type'='reversal' then
                    select p.purchase_id into target from account_transactions t
                        join purchase_payments p on p.company_id=t.company_id and p.id=t.source_id
                        where t.company_id=tenant and t.id=nullif(item.data->>'reversal_of_transaction_id','')::uuid
                          and t.source_type='purchase_payment';
                end if;
                if target is not null then
                    if exists(select 1 from purchases where company_id=tenant and id=target
                              and purchase_gl_voucher_id is not null) then
                        perform pg_advisory_xact_lock(hashtextextended('gl-period:' || tenant::text,0));
                    end if;
                    perform 1 from purchases where company_id=tenant and id=target for update;
                    if exists(select 1 from purchases where company_id=tenant and id=target
                              and (purchase_gl_service_attested or purchase_gl_voucher_id is not null)) then
                        permitted := purchase_payment_gl_authorized(tenant)
                            and current_setting('transaction_isolation')='read committed'
                            and ((TG_TABLE_NAME='purchase_payments' and TG_OP='INSERT')
                              or (TG_TABLE_NAME='purchase_payments' and TG_OP='UPDATE'
                                  and to_jsonb(old)->>'reversed_at' is null and to_jsonb(old)->>'reversed_by_transaction_id' is null
                                  and to_jsonb(new)->>'reversed_at' is not null and to_jsonb(new)->>'reversed_by_transaction_id' is not null
                                  and (to_jsonb(new)-array['reversed_at','reversed_by_transaction_id'])=
                                      (to_jsonb(old)-array['reversed_at','reversed_by_transaction_id']))
                              or (TG_TABLE_NAME='account_transactions' and TG_OP='INSERT'
                                  and item.data->>'source_type' in ('purchase_payment','reversal'))
                              or (TG_TABLE_NAME='account_transactions' and TG_OP='UPDATE'
                                  and item.data->>'source_type' in ('purchase_payment','reversal')
                                  and to_jsonb(old)->>'cash_gl_voucher_id' is null
                                  and to_jsonb(new)->>'cash_gl_voucher_id' is not null
                                  and (to_jsonb(new)-'cash_gl_voucher_id')=(to_jsonb(old)-'cash_gl_voucher_id')));
                        if permitted is distinct from true then
                            raise exception 'Payments and stock on ledger-linked service purchases require reviewed payment GL'
                                using errcode='23514';
                        end if;
                    end if;
                end if;
            end loop;
            if TG_OP='DELETE' then return old; end if;
            return new;
        end $$;

        create or replace function purchase_gl_purchase_guard() returns trigger language plpgsql
            set search_path=pg_catalog,public,pg_temp as $$
        begin
            if TG_OP='DELETE' then
                if old.purchase_gl_service_attested or old.purchase_gl_voucher_id is not null then
                    raise exception 'Ledger-linked purchases cannot be deleted';
                end if;
                return old;
            end if;
            if TG_OP='INSERT' then
                perform 1 from companies where id=new.company_id for share;
                if exists(select 1 from purchase_gl_policies where company_id=new.company_id and active)
                   and not new.purchase_gl_service_attested then
                    raise exception 'Active purchase policy requires reviewed and linked service purchases';
                end if;
                if new.purchase_gl_service_attested and
                   purchase_gl_reviewer_allowed(new.company_id,new.purchase_gl_reviewed_by) is distinct from true then
                    raise exception 'Service purchase requires tenant owner or administrator review';
                end if;
                return new;
            end if;
            if old.purchase_gl_voucher_id is not null then
                if old.status='POSTED' and new.status='CANCELLED'
                   and new.cancelled_at>=old.purchase_date and length(trim(new.cancellation_reason))>0
                   and (to_jsonb(new)-array['status','cancelled_at','cancellation_reason']) =
                       (to_jsonb(old)-array['status','cancelled_at','cancellation_reason'])
                   and exists(select 1 from gl_vouchers v where v.company_id=old.company_id
                       and v.reversal_of=old.purchase_gl_voucher_id and v.posted
                       and v.source_type='purchase_service_cancellation' and v.source_id=old.id::text
                       and v.voucher_date=new.cancelled_at) then return new; end if;
                if purchase_payment_gl_authorized(new.company_id)
                   and current_setting('transaction_isolation')='read committed'
                   and old.status='POSTED' and new.status='POSTED'
                   and (to_jsonb(new)-array['amount_paid','payment_status']) =
                       (to_jsonb(old)-array['amount_paid','payment_status']) then return new; end if;
                raise exception 'Ledger-linked purchases are immutable except for linked payments and cancellation';
            end if;
            if new.purchase_gl_service_attested is distinct from old.purchase_gl_service_attested then
                raise exception 'Purchase service review cannot be retroactively changed';
            end if;
            if new.purchase_gl_reviewed_by is distinct from old.purchase_gl_reviewed_by then
                raise exception 'Purchase service reviewer cannot change';
            end if;
            if old.purchase_gl_service_attested and (
                new.purchase_gl_voucher_id is null or
                (to_jsonb(new)-'purchase_gl_voucher_id')<>(to_jsonb(old)-'purchase_gl_voucher_id')
            ) then raise exception 'Reviewed purchase only permits voucher attachment'; end if;
            if new.purchase_gl_voucher_id is not null and not old.purchase_gl_service_attested then
                raise exception 'Legacy purchases cannot be attached to this ledger';
            end if;
            return new;
        end $$;

        create function purchase_payment_gl_assert_purchase(tenant uuid, purchase_id uuid) returns void
            language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        declare i public.purchases%rowtype; paid numeric; expected_status text;
        begin
            select * into i from public.purchases where company_id=tenant and id=purchase_id;
            if not found or i.purchase_gl_voucher_id is null then return; end if;
            if exists(
                select 1 from public.purchase_payments p
                left join public.purchase_payment_gl_links x on x.company_id=p.company_id and x.payment_id=p.id
                left join public.account_transactions t on t.company_id=x.company_id and t.id=x.transaction_id
                left join public.cash_gl_mappings m on m.company_id=p.company_id and m.account_id=p.account_id
                left join public.purchase_gl_policies s on s.company_id=p.company_id
                left join public.gl_vouchers v on v.company_id=t.company_id and v.id=t.cash_gl_voucher_id
                left join public.account_transactions rev on rev.company_id=p.company_id
                    and rev.id=p.reversed_by_transaction_id
                left join public.gl_vouchers rv on rv.company_id=rev.company_id and rv.id=rev.cash_gl_voucher_id
                where p.company_id=tenant and p.purchase_id=i.id and (
                    x.payment_id is null or t.id is null or p.idempotency_key is null
                    or (select count(*) from public.account_transactions z where z.company_id=p.company_id
                        and z.source_type='purchase_payment' and z.source_id=p.id)<>1
                    or t.source_type is distinct from 'purchase_payment' or t.source_id is distinct from p.id
                    or t.reversal_of_transaction_id is not null or t.to_account_id is not null
                    or t.from_account_id is distinct from p.account_id or t.amount is distinct from p.amount
                    or t.transaction_date is distinct from p.payment_date or p.payment_date<i.purchase_date
                    or t.payment_mode is distinct from p.payment_mode or t.reference is distinct from p.reference
                    or (i.status='CANCELLED' and (p.payment_date>i.cancelled_at
                        or rev.transaction_date>i.cancelled_at))
                    or v.id is null or v.posted is distinct from true
                    or v.source_type is distinct from 'account_transaction' or v.source_id is distinct from t.id::text
                    or v.voucher_date is distinct from p.payment_date or v.reversal_of is not null
                    or m.ledger_account_id is null or s.payable_account_id is null
                    or (select count(*) from public.gl_lines l where l.company_id=v.company_id and l.voucher_id=v.id)<>2
                    or not exists(select 1 from public.gl_lines l where l.company_id=v.company_id and l.voucher_id=v.id
                        and l.account_id=m.ledger_account_id and l.credit=p.amount and l.debit=0)
                    or not exists(select 1 from public.gl_lines l where l.company_id=v.company_id and l.voucher_id=v.id
                        and l.account_id=s.payable_account_id and l.debit=p.amount and l.credit=0)
                    or not exists(select 1 from public.posting_requests q where q.company_id=p.company_id
                        and q.operation='purchase_payment:' || i.id::text and q.request_key=p.idempotency_key
                        and q.response->>'payment_id'=p.id::text and q.response->'purchase'->>'id'=i.id::text)
                    or ((p.reversed_at is null) is distinct from (p.reversed_by_transaction_id is null))
                    or (p.reversed_at is null and exists(select 1 from public.account_transactions z
                        where z.company_id=t.company_id and z.reversal_of_transaction_id=t.id))
                    or (p.reversed_at is not null and (rev.id is null or rev.reversal_of_transaction_id is distinct from t.id
                        or rev.source_type is distinct from 'reversal' or rev.source_id is distinct from t.id
                        or rev.amount is distinct from t.amount or rev.from_account_id is distinct from t.to_account_id
                        or rev.to_account_id is distinct from t.from_account_id or rev.transaction_date<t.transaction_date
                        or rv.id is null or rv.posted is distinct from true or rv.reversal_of is distinct from v.id))
                )
            ) then raise exception 'Purchase payment requires its exact source, cash, voucher and retry link' using errcode='23514'; end if;
            select coalesce(sum(amount) filter (where reversed_at is null),0) into paid
                from public.purchase_payments p where p.company_id=tenant and p.purchase_id=i.id;
            expected_status := case when paid<=0 then 'UNPAID'
                                    when paid>=i.total then 'PAID' else 'PARTIAL' end;
            if paid>i.total or i.amount_paid is distinct from paid or i.payment_status is distinct from expected_status
               or (i.status='CANCELLED' and paid<>0) then
                raise exception 'Purchase totals must match linked payments' using errcode='23514';
            end if;
        end $$;
        revoke all on function purchase_payment_gl_assert_purchase(uuid,uuid) from public;

        create or replace function purchase_gl_verify_purchase() returns trigger language plpgsql
            security definer set search_path=pg_catalog,public,pg_temp as $$
        declare i public.purchases%rowtype; p public.purchase_gl_policies%rowtype; v public.gl_vouchers%rowtype;
        begin
            select * into i from public.purchases where id=new.id and company_id=new.company_id;
            if not found then return null; end if;
            if not i.purchase_gl_service_attested and i.purchase_gl_voucher_id is null then
                if TG_OP='INSERT' and exists(select 1 from public.purchase_gl_policies where company_id=i.company_id and active) then
                    raise exception 'Active purchase policy requires a linked voucher for every new purchase';
                end if;
                return null;
            end if;
            if current_setting('transaction_isolation')<>'read committed' then
                raise exception 'Purchase ledger requires read committed isolation';
            end if;
            select * into p from public.purchase_gl_policies where company_id=i.company_id;
            select * into v from public.gl_vouchers where company_id=i.company_id and id=i.purchase_gl_voucher_id;
            if not coalesce(p.active,false) or i.purchase_gl_service_attested is distinct from true
               or i.gst_total is distinct from 0
               or i.gst_review is not null
               or i.receipt_type is distinct from 'SERVICE' or i.receipt_status is distinct from 'PENDING'
               or i.received_at is not null or i.received_notes is not null
               or i.account_id is not null or nullif(i.payment_mode,'') is not null
               or (i.status='POSTED' and (i.cancelled_at is not null or i.cancellation_reason is not null))
               or (i.status is distinct from 'POSTED' and not coalesce(
                   i.status='CANCELLED' and length(trim(i.cancellation_reason))>0 and
                   exists(select 1 from public.gl_vouchers r where r.company_id=i.company_id
                       and r.reversal_of=i.purchase_gl_voucher_id and r.posted
                       and r.source_type='purchase_service_cancellation' and r.source_id=i.id::text
                       and r.voucher_date=i.cancelled_at),false))
               or i.total is null or i.subtotal is null or i.total<=0 or i.total<>i.subtotal
               or i.total<>round(i.total,2) or i.total>999999999999.99
               or jsonb_typeof(i.line_items) is distinct from 'array' or jsonb_array_length(i.line_items)=0
               or exists(select 1 from jsonb_array_elements(i.line_items) line
                    where nullif(line->>'product_id','') is not null or nullif(line->>'variant_id','') is not null
                       or coalesce((line->>'gst_rate')::numeric,-1)<>0
                       or coalesce((line->>'gst_amount')::numeric,-1)<>0
                       or coalesce((line->>'quantity')::numeric,0)<=0
                       or coalesce((line->>'rate')::numeric,-1)<0
                       or (line->>'taxable')::numeric<>round((line->>'quantity')::numeric*(line->>'rate')::numeric,2)
                       or coalesce((line->>'taxable')::numeric,-1)<0
                       or (line->>'taxable')::numeric<>round((line->>'taxable')::numeric,2))
               or coalesce((select sum((line->>'taxable')::numeric) from jsonb_array_elements(i.line_items) line),-1)<>i.subtotal
               or exists(select 1 from public.account_transactions where company_id=i.company_id and source_type='purchase' and source_id=i.id)
               or exists(select 1 from public.stock_movements where company_id=i.company_id
                         and reference_type in ('purchase_receipt','purchase_cancellation') and reference_id=i.id)
               or v.posted is distinct from true or v.source_type is distinct from 'purchase_service'
               or v.source_id is distinct from i.id::text or v.voucher_date is distinct from i.purchase_date
               or v.reversal_of is not null
               or (select count(*) from public.gl_lines where company_id=i.company_id and voucher_id=v.id)<>2
               or not exists(select 1 from public.gl_lines where company_id=i.company_id and voucher_id=v.id
                   and account_id=p.expense_account_id and debit=i.total and credit=0)
               or not exists(select 1 from public.gl_lines where company_id=i.company_id and voucher_id=v.id
                   and account_id=p.payable_account_id and credit=i.total and debit=0) then
                raise exception 'Invalid reviewed service purchase ledger linkage';
            end if;
            perform public.purchase_payment_gl_assert_purchase(i.company_id,i.id);
            return null;
        end $$;

        create function purchase_payment_gl_verify_row() returns trigger language plpgsql
            security definer set search_path=pg_catalog,public,pg_temp as $$
        declare tenant uuid; purchase_id uuid; payment_id uuid;
        begin
            tenant:=NEW.company_id;
            if TG_TABLE_NAME='purchase_payment_gl_links' then
                payment_id:=NEW.payment_id;
            elsif TG_TABLE_NAME='purchase_payments' then
                payment_id:=NEW.id;
            elsif TG_TABLE_NAME='account_transactions' then
                if NEW.source_type='purchase_payment' then
                    payment_id:=NEW.source_id;
                elsif NEW.source_type='reversal' then
                    select source_id into payment_id from public.account_transactions
                        where company_id=tenant and id=NEW.reversal_of_transaction_id
                          and source_type='purchase_payment';
                end if;
            end if;
            if payment_id is not null then
                select p.purchase_id into purchase_id from public.purchase_payments p
                    where p.company_id=tenant and p.id=payment_id;
            end if;
            if TG_TABLE_NAME='purchase_payment_gl_links' and not exists(
                select 1 from public.purchases where company_id=tenant and id=purchase_id
                    and purchase_gl_voucher_id is not null
            ) then raise exception 'Payment link requires a ledger-linked purchase' using errcode='23514'; end if;
            if purchase_id is not null then
                perform public.purchase_payment_gl_assert_purchase(tenant,purchase_id);
            end if;
            return null;
        end $$;
        create constraint trigger purchase_payment_gl_verify_link after insert on purchase_payment_gl_links
            deferrable initially deferred for each row execute function purchase_payment_gl_verify_row();
        create constraint trigger purchase_payment_gl_verify_payment after insert or update on purchase_payments
            deferrable initially deferred for each row execute function purchase_payment_gl_verify_row();
        create constraint trigger purchase_payment_gl_verify_transaction after insert or update on account_transactions
            deferrable initially deferred for each row execute function purchase_payment_gl_verify_row();

        create function purchase_payment_gl_retry_guard() returns trigger language plpgsql
            security definer set search_path=pg_catalog,public,pg_temp as $$
        begin
            if TG_OP <> 'INSERT' and exists(
                select 1 from public.purchase_payment_gl_links l
                where l.company_id=OLD.company_id and l.payment_id::text=OLD.response->>'payment_id'
                  and OLD.operation like 'purchase_payment:%'
            ) then raise exception 'Linked purchase payment retry history is immutable' using errcode='23514'; end if;
            if TG_OP='DELETE' then return OLD; end if;
            return NEW;
        end $$;
        create trigger purchase_payment_gl_retry_guard before insert or update or delete on posting_requests
            for each row execute function purchase_payment_gl_retry_guard();
    """)


def downgrade():
    raise NotImplementedError("Purchase payment ledger links and reversals must be preserved")
