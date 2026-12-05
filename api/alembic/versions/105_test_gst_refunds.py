"""Add default-off test-only GST customer refund obligations."""
from alembic import op

revision = "105_test_gst_refunds"
down_revision = "104_test_inventory_receipt"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        do $$ declare relation_name text; begin
            foreach relation_name in array array['companies','invoices','receivables',
                'receivable_payments','account_transactions','accounts','cash_gl_mappings',
                'gl_accounts','gl_vouchers','gl_lines','test_sales_gst_links','test_gst_collection_links',
                'test_gst_refund_liability_reviews','test_gst_refund_review_allowlist',
                'test_gst_collection_allowlist','service_gl_policy_test_allowlist',
                'accounting_period_locks','posting_requests'] loop
                if row_security_active(('public.' || relation_name)::regclass) then
                    raise exception 'Migration owner cannot safely inspect %', relation_name;
                end if;
            end loop;
            if exists(select 1 from public.gl_vouchers where source_type='test_gst_refund_obligation') then
                raise exception 'Reserved refund obligation voucher source already exists';
            end if;
        end $$;
        create table public.test_gst_refund_allowlist (
            company_id uuid primary key references public.companies(id),
            reason text not null check(length(btrim(reason)) between 1 and 500)
        );
        revoke all on public.test_gst_refund_allowlist from public,tenali_runtime;
        create table public.test_gst_refund_obligations (
            id uuid primary key default gen_random_uuid(),
            company_id uuid not null references public.companies(id),
            invoice_id uuid not null references public.invoices(id),
            payment_id uuid not null references public.receivable_payments(id),
            collection_transaction_id uuid not null references public.account_transactions(id),
            review_id uuid not null references public.test_gst_refund_liability_reviews(id),
            obligation_voucher_id uuid not null,
            cancellation_date date not null,
            amount numeric(14,2) not null check(amount>0 and amount<>'NaN'::numeric),
            unique(company_id,id),
            unique(company_id,payment_id),
            unique(company_id,obligation_voucher_id),
            foreign key(company_id,obligation_voucher_id) references public.gl_vouchers(company_id,id)
        );
        create table public.test_gst_refund_payouts (
            id uuid primary key default gen_random_uuid(),
            company_id uuid not null references public.companies(id),
            obligation_id uuid not null,
            transaction_id uuid not null references public.account_transactions(id),
            voucher_id uuid not null,
            account_id uuid not null references public.accounts(id),
            paid_on date not null,
            payment_mode text not null check(length(btrim(payment_mode)) between 1 and 50),
            reference text not null check(length(btrim(reference)) between 1 and 200),
            notes text not null check(length(btrim(notes)) between 1 and 1000),
            paid_by uuid not null references public.tenant_users(id),
            unique(company_id,obligation_id),
            unique(company_id,transaction_id),
            unique(company_id,voucher_id),
            foreign key(company_id,obligation_id) references public.test_gst_refund_obligations(company_id,id),
            foreign key(company_id,voucher_id) references public.gl_vouchers(company_id,id)
        );
        alter table public.test_gst_refund_obligations enable row level security;
        alter table public.test_gst_refund_payouts enable row level security;
        create policy test_gst_refund_obligation_scope on public.test_gst_refund_obligations
            to tenali_runtime using(company_id=public.tenali_current_company());
        create policy test_gst_refund_payout_scope on public.test_gst_refund_payouts
            to tenali_runtime using(company_id=public.tenali_current_company());
        revoke all on public.test_gst_refund_obligations,public.test_gst_refund_payouts from public,tenali_runtime;
        grant select on public.test_gst_refund_obligations,public.test_gst_refund_payouts to tenali_runtime;

        create function public.test_gst_refund_immutable() returns trigger
        language plpgsql as $$
        begin
            raise exception 'Test GST refund evidence is immutable' using errcode='23514';
        end $$;
        create trigger test_gst_refund_obligation_immutable before update or delete
            on public.test_gst_refund_obligations for each row execute function public.test_gst_refund_immutable();
        create trigger test_gst_refund_payout_immutable before update or delete
            on public.test_gst_refund_payouts for each row execute function public.test_gst_refund_immutable();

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
                         and ((p.reversed_at is null and not exists(
                                 select 1 from public.test_gst_refund_obligations o
                                 where o.company_id=p.company_id and o.payment_id=p.id
                                   and o.invoice_id=OLD.id and o.amount=p.amount
                                   and o.cancellation_date=NEW.cancelled_at))
                           or (p.reversed_at is not null and
                               (t.id is null or t.transaction_date>NEW.cancelled_at))))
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
                raise exception 'Test GST invoice mutation requires linked collection or fully evidenced cancellation'
                    using errcode='23514';
            end if;
            if TG_OP='DELETE' then return OLD; end if;
            return NEW;
        end $$;

        alter function public.test_gst_collection_assert_invoice(uuid,uuid)
            rename to test_gst_collection_assert_invoice_095;
        create function public.test_gst_collection_assert_invoice(tenant uuid, invoice uuid) returns void
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        declare i public.invoices%rowtype; r public.receivables%rowtype; received numeric;
        begin
            if not exists(select 1 from public.test_gst_refund_obligations
                          where company_id=tenant and invoice_id=invoice) then
                perform public.test_gst_collection_assert_invoice_095(tenant,invoice);
                return;
            end if;
            select * into i from public.invoices where company_id=tenant and id=invoice;
            select * into r from public.receivables where company_id=tenant and invoice_id=invoice;
            if i.id is null or i.status<>'CANCELLED' or i.cancelled_at is null
               or r.id is null or r.status<>'SETTLED' or r.party_id is distinct from i.customer_party_id
               or r.amount_due is distinct from i.total then
                raise exception 'Test GST refund requires its cancelled invoice and settled receivable' using errcode='23514';
            end if;
            if exists(
                select 1 from public.receivable_payments p
                left join public.test_gst_refund_obligations o
                  on o.company_id=p.company_id and o.payment_id=p.id
                left join public.test_gst_collection_links c
                  on c.company_id=p.company_id and c.payment_id=p.id
                left join public.account_transactions t
                  on t.company_id=c.company_id and t.id=c.transaction_id
                left join public.gl_vouchers v
                  on v.company_id=o.company_id and v.id=o.obligation_voucher_id
                left join public.test_gst_refund_liability_reviews review
                  on review.company_id=o.company_id and review.id=o.review_id
                left join public.test_sales_gst_links sale
                  on sale.company_id=o.company_id and sale.invoice_id=o.invoice_id
                left join public.sales_gst_mapping_reviews m on m.id=sale.mapping_id and m.company_id=sale.company_id
                where p.company_id=tenant and p.receivable_id=r.id and p.reversed_at is null and (
                    o.id is null or o.invoice_id is distinct from i.id or o.amount is distinct from p.amount
                    or o.cancellation_date is distinct from i.cancelled_at or p.payment_date>i.cancelled_at
                    or t.id is null or o.collection_transaction_id is distinct from t.id
                    or review.id is null or review.sales_mapping_id is distinct from sale.mapping_id
                    or v.id is null or not v.posted or v.source_type<>'test_gst_refund_obligation'
                    or v.source_id is distinct from o.id::text or v.voucher_date is distinct from i.cancelled_at
                    or v.reversal_of is not null
                    or (select count(*) from public.gl_lines l where l.company_id=tenant and l.voucher_id=v.id)<>2
                    or not exists(select 1 from public.gl_lines l where l.company_id=tenant and l.voucher_id=v.id
                        and l.account_id=m.receivable_account_id and l.debit=o.amount and l.credit=0)
                    or not exists(select 1 from public.gl_lines l where l.company_id=tenant and l.voucher_id=v.id
                        and l.account_id=review.liability_account_id and l.credit=o.amount and l.debit=0)
                )
            ) or exists(
                select 1 from public.test_gst_refund_obligations o
                left join public.receivable_payments p
                  on p.company_id=o.company_id and p.id=o.payment_id and p.receivable_id=r.id
                where o.company_id=tenant and o.invoice_id=invoice
                  and (p.id is null or p.reversed_at is not null)
            ) then
                raise exception 'Test GST refund obligations do not match their collections' using errcode='23514';
            end if;
            select coalesce(sum(amount),0) into received from public.receivable_payments
              where company_id=tenant and receivable_id=r.id and reversed_at is null;
            if received<=0 or received>i.total or r.amount_received is distinct from received
               or i.amount_received is distinct from received then
                raise exception 'Test GST refund totals do not match' using errcode='23514';
            end if;
        end $$;
        revoke all on function public.test_gst_collection_assert_invoice(uuid,uuid) from public,tenali_runtime;

        create table public.test_gst_refund_authorizations (
            company_id uuid not null,
            transaction_id bigint not null,
            primary key(company_id,transaction_id)
        );
        revoke all on public.test_gst_refund_authorizations from public,tenali_runtime;
        create function public.test_gst_refund_guard() returns trigger
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        declare tenant uuid; authorized boolean; data jsonb;
        begin
            data := case when TG_OP='DELETE' then to_jsonb(OLD) else to_jsonb(NEW) end;
            tenant := (data->>'company_id')::uuid;
            authorized := exists(select 1 from public.test_gst_refund_authorizations
                where company_id=tenant and transaction_id=txid_current());
            if TG_TABLE_NAME='gl_vouchers' then
                if data->>'source_type'='test_gst_refund_obligation' and not authorized then
                    raise exception 'Refund obligation vouchers require protected posting' using errcode='23514';
                end if;
                if nullif(data->>'reversal_of','') is not null and (
                    exists(select 1 from public.test_gst_refund_obligations o
                        where o.company_id=tenant and o.obligation_voucher_id=(data->>'reversal_of')::uuid)
                    or exists(select 1 from public.test_gst_refund_payouts p
                        where p.company_id=tenant and p.voucher_id=(data->>'reversal_of')::uuid)
                ) then raise exception 'Test GST refund vouchers cannot be reversed' using errcode='23514'; end if;
            elsif TG_TABLE_NAME='gl_lines' then
                -- Lock before checking reservation so a concurrent first obligation
                -- cannot commit between this check and the account foreign-key check.
                perform 1 from public.gl_accounts where company_id=tenant
                    and id=(data->>'account_id')::uuid for key share;
                if not authorized and exists(
                    select 1 from public.test_gst_refund_obligations o
                    join public.test_gst_refund_liability_reviews r on r.company_id=o.company_id and r.id=o.review_id
                    where o.company_id=tenant and r.liability_account_id=(data->>'account_id')::uuid
                ) then raise exception 'Refund liability ledger is reserved' using errcode='23514'; end if;
            elsif TG_TABLE_NAME='account_transactions' and TG_OP='INSERT' then
                if nullif(data->>'reversal_of_transaction_id','') is not null and exists(
                    select 1 from public.test_gst_refund_payouts p where p.company_id=tenant
                      and p.transaction_id=(data->>'reversal_of_transaction_id')::uuid
                ) then raise exception 'Test GST refund payouts cannot be reversed' using errcode='23514'; end if;
            end if;
            if TG_OP='DELETE' then return OLD; end if;
            return NEW;
        end $$;
        revoke all on function public.test_gst_refund_guard() from public,tenali_runtime;
        create trigger test_gst_refund_voucher_guard before insert or update or delete on public.gl_vouchers
            for each row execute function public.test_gst_refund_guard();
        create trigger test_gst_refund_line_guard before insert or update or delete on public.gl_lines
            for each row execute function public.test_gst_refund_guard();
        create trigger test_gst_refund_transaction_guard before insert on public.account_transactions
            for each row execute function public.test_gst_refund_guard();

        create function public.test_gst_refund_authorized(tenant uuid, reviewer uuid) returns boolean
        language sql volatile security definer set search_path=pg_catalog,public,pg_temp as $$
            select tenant=public.tenali_current_company()
               and current_setting('transaction_isolation')='read committed'
               and exists(select 1 from public.test_gst_refund_allowlist where company_id=tenant)
               and exists(select 1 from public.test_gst_refund_review_allowlist where company_id=tenant)
               and public.test_gst_collection_authorized(tenant)
               and public.borrowing_gl_review_authorized(tenant,reviewer)
        $$;
        revoke all on function public.test_gst_refund_authorized(uuid,uuid) from public;
        grant execute on function public.test_gst_refund_authorized(uuid,uuid) to tenali_runtime;

        create function public.test_gst_refund_lock_authorization(tenant uuid, actor uuid) returns void
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        begin
            perform pg_advisory_xact_lock(hashtextextended('gl-period:' || tenant::text,0));
            perform 1 from public.test_gst_refund_allowlist where company_id=tenant for share;
            perform 1 from public.test_gst_refund_review_allowlist where company_id=tenant for share;
            perform 1 from public.service_gl_policy_test_allowlist where company_id=tenant for share;
            perform 1 from public.test_gst_collection_allowlist where company_id=tenant for share;
            perform 1 from public.companies where id=tenant for share;
            if public.test_gst_refund_authorized(tenant,actor) is distinct from true then
                raise exception 'Verified reviewer and test refund allowlists are required' using errcode='42501';
            end if;
        end $$;
        revoke all on function public.test_gst_refund_lock_authorization(uuid,uuid) from public,tenali_runtime;

        create function public.test_gst_cancel_with_refunds(
            tenant uuid, actor uuid, invoice uuid, review uuid, cancellation_date date, reason text,
            confirmation text
        ) returns table(obligation_id uuid, payment_id uuid, amount numeric, replayed boolean)
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        declare i public.invoices%rowtype; r public.receivables%rowtype;
                mapping public.sales_gst_mapping_reviews%rowtype;
                approval public.test_gst_refund_liability_reviews%rowtype;
                sale public.test_sales_gst_links%rowtype;
                payment_row record; sale_reversal uuid; obligation uuid; voucher uuid;
        begin
            if tenant is null or invoice is null or review is null or cancellation_date is null
               or length(btrim(coalesce(reason,''))) not between 1 and 1000
               or confirmation is distinct from 'CREATE TEST REFUND OBLIGATIONS' then
                raise exception 'Explicit test cancellation details are required' using errcode='23514';
            end if;
            perform public.test_gst_refund_lock_authorization(tenant,actor);
            select * into i from public.invoices where company_id=tenant and id=invoice for update;
            if not found then raise exception 'Test GST invoice not found' using errcode='23514'; end if;
            if i.status='CANCELLED' then
                if i.cancelled_at is distinct from cancellation_date or i.cancellation_reason is distinct from reason
                   or not exists(select 1 from public.test_gst_refund_obligations o
                                 where o.company_id=tenant and o.invoice_id=invoice)
                   or exists(select 1 from public.test_gst_refund_obligations o
                             where o.company_id=tenant and o.invoice_id=invoice and o.review_id<>review) then
                    raise exception 'Cancellation already recorded with different details' using errcode='23505';
                end if;
                return query select o.id,o.payment_id,o.amount,true from public.test_gst_refund_obligations o
                    where o.company_id=tenant and o.invoice_id=invoice order by o.payment_id;
                return;
            end if;
            if i.status<>'POSTED' or cancellation_date<i.invoice_date or cancellation_date>current_date
               or exists(select 1 from public.accounting_period_locks
                         where company_id=tenant and is_active and cancellation_date between period_start and period_end)
               or exists(select 1 from public.receivables rec join public.receivable_payments pay
                         on pay.company_id=rec.company_id and pay.receivable_id=rec.id
                         left join public.account_transactions t
                           on t.company_id=pay.company_id and t.id=pay.reversed_by_transaction_id
                         where rec.company_id=tenant and rec.invoice_id=invoice
                           and (pay.payment_date>cancellation_date or t.transaction_date>cancellation_date)) then
                raise exception 'Cancellation date or period is invalid' using errcode='23514';
            end if;
            select * into sale from public.test_sales_gst_links where company_id=tenant and invoice_id=invoice;
            select * into approval from public.test_gst_refund_liability_reviews where company_id=tenant and id=review;
            if sale.invoice_id is null or approval.id is null or approval.sales_mapping_id<>sale.mapping_id then
                raise exception 'Matching reviewed test GST refund mapping is required' using errcode='23514';
            end if;
            select * into mapping from public.sales_gst_mapping_reviews where company_id=tenant and id=sale.mapping_id;
            perform 1 from public.gl_accounts where company_id=tenant and id=approval.liability_account_id for update;
            if mapping.id is null or not exists(select 1 from public.gl_accounts
                where company_id=tenant and id=approval.liability_account_id and is_active and account_type='liability')
               or exists(select 1 from public.gl_lines l
                   where l.company_id=tenant and l.account_id=approval.liability_account_id
                     and not exists(select 1 from public.test_gst_refund_obligations o
                         where o.company_id=l.company_id and o.obligation_voucher_id=l.voucher_id)
                     and not exists(select 1 from public.test_gst_refund_payouts x
                         where x.company_id=l.company_id and x.voucher_id=l.voucher_id)) then
                raise exception 'Refund liability ledger is inactive or has unrelated postings' using errcode='23514';
            end if;
            perform public.test_gst_collection_assert_invoice_095(tenant,invoice);
            select * into r from public.receivables where company_id=tenant and invoice_id=invoice for update;
            if r.id is null or not exists(select 1 from public.receivable_payments
                    where company_id=tenant and receivable_id=r.id and reversed_at is null) then
                raise exception 'A currently collected test GST invoice is required' using errcode='23514';
            end if;
            insert into public.test_gst_refund_authorizations values(tenant,txid_current());
            insert into public.gl_vouchers(company_id,voucher_date,description,source_type,source_id,payload_hash,reversal_of,created_by)
            values(tenant,cancellation_date,'Cancelled test GST service invoice ' || invoice::text,
                   'test_sales_gst_cancellation',invoice::text,
                   encode(sha256(convert_to(invoice::text||cancellation_date::text||reason||review::text,'UTF8')),'hex'),
                   sale.voucher_id,actor)
            returning id into sale_reversal;
            insert into public.gl_lines(company_id,voucher_id,line_no,account_id,debit,credit)
                select tenant,sale_reversal,line_no,account_id,credit,debit from public.gl_lines
                where company_id=tenant and voucher_id=sale.voucher_id order by line_no;
            update public.gl_vouchers set posted=true where company_id=tenant and id=sale_reversal;
            for payment_row in select pay.id,pay.amount,link.transaction_id from public.receivable_payments pay
                join public.test_gst_collection_links link
                  on link.company_id=pay.company_id and link.payment_id=pay.id
                where pay.company_id=tenant and pay.receivable_id=r.id and pay.reversed_at is null order by pay.id
            loop
                obligation := gen_random_uuid();
                insert into public.gl_vouchers(company_id,voucher_date,description,source_type,source_id,payload_hash,created_by)
                values(tenant,cancellation_date,'Test GST customer refund obligation ' || obligation::text,
                       'test_gst_refund_obligation',obligation::text,
                       encode(sha256(convert_to(obligation::text||payment_row.amount::text||review::text,'UTF8')),'hex'),actor)
                returning id into voucher;
                insert into public.test_gst_refund_obligations
                    (id,company_id,invoice_id,payment_id,collection_transaction_id,review_id,
                     obligation_voucher_id,cancellation_date,amount)
                values(obligation,tenant,invoice,payment_row.id,payment_row.transaction_id,review,voucher,cancellation_date,payment_row.amount);
                insert into public.gl_lines(company_id,voucher_id,line_no,account_id,debit,credit)
                    values(tenant,voucher,1,mapping.receivable_account_id,payment_row.amount,0),
                          (tenant,voucher,2,approval.liability_account_id,0,payment_row.amount);
                update public.gl_vouchers set posted=true where company_id=tenant and id=voucher;
            end loop;
            update public.receivables set status='SETTLED',updated_at=now() where company_id=tenant and id=r.id;
            update public.invoices set status='CANCELLED',cancelled_at=cancellation_date,cancellation_reason=reason
                where company_id=tenant and id=invoice;
            delete from public.test_gst_refund_authorizations a
                where a.company_id=tenant and a.transaction_id=txid_current();
            return query select o.id,o.payment_id,o.amount,false from public.test_gst_refund_obligations o
                where o.company_id=tenant and o.invoice_id=invoice order by o.payment_id;
        end $$;
        revoke all on function public.test_gst_cancel_with_refunds(uuid,uuid,uuid,uuid,date,text,text) from public;
        grant execute on function public.test_gst_cancel_with_refunds(uuid,uuid,uuid,uuid,date,text,text) to tenali_runtime;

        create function public.test_gst_settle_refund(
            tenant uuid, actor uuid, obligation uuid, cash_account uuid, paid_on date,
            mode text, reference text, notes text, confirmation text
        ) returns table(payout_id uuid, transaction_id uuid, voucher_id uuid, replayed boolean)
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        declare o public.test_gst_refund_obligations%rowtype;
                prior public.test_gst_refund_payouts%rowtype;
                i public.invoices%rowtype; review public.test_gst_refund_liability_reviews%rowtype;
                cash_ledger uuid; tx uuid; voucher uuid; payout uuid;
        begin
            if tenant is null or obligation is null or cash_account is null or paid_on is null
               or length(btrim(coalesce(mode,''))) not between 1 and 50
               or length(btrim(coalesce(reference,''))) not between 1 and 200
               or length(btrim(coalesce(notes,''))) not between 1 and 1000
               or confirmation is distinct from 'RECORD ACTUAL TEST REFUND' then
                raise exception 'Explicit actual test refund details are required' using errcode='23514';
            end if;
            perform public.test_gst_refund_lock_authorization(tenant,actor);
            select * into o from public.test_gst_refund_obligations
                where company_id=tenant and id=obligation for update;
            if not found then raise exception 'Test refund obligation not found' using errcode='23514'; end if;
            select * into prior from public.test_gst_refund_payouts
                where company_id=tenant and obligation_id=obligation;
            if prior.id is not null then
                if prior.account_id is distinct from cash_account or prior.paid_on is distinct from paid_on
                   or prior.payment_mode is distinct from mode or prior.reference is distinct from reference
                   or prior.notes is distinct from notes or prior.paid_by is distinct from actor then
                    raise exception 'Refund already settled with different details' using errcode='23505';
                end if;
                return query select prior.id,prior.transaction_id,prior.voucher_id,true;
                return;
            end if;
            select * into i from public.invoices where company_id=tenant and id=o.invoice_id for update;
            select * into review from public.test_gst_refund_liability_reviews
                where company_id=tenant and id=o.review_id;
            if i.id is null or i.status<>'CANCELLED' or i.cancelled_at is distinct from o.cancellation_date
               or review.id is null or paid_on<o.cancellation_date or paid_on>current_date
               or exists(select 1 from public.accounting_period_locks
                         where company_id=tenant and is_active and paid_on between period_start and period_end) then
                raise exception 'Refund date or period is invalid' using errcode='23514';
            end if;
            perform public.test_gst_collection_assert_invoice(tenant,i.id);
            select m.ledger_account_id into cash_ledger from public.cash_gl_mappings m
                join public.accounts a on a.company_id=m.company_id and a.id=m.account_id
                join public.gl_accounts g on g.company_id=m.company_id and g.id=m.ledger_account_id
                where m.company_id=tenant and m.account_id=cash_account and a.is_active
                  and a.account_type in ('cash','bank') and a.party_id is null and a.opening_balance=0
                  and g.is_active and g.account_type='asset' for share of a,g,m;
            perform 1 from public.gl_accounts where company_id=tenant and id=review.liability_account_id
                and is_active and account_type='liability' for share;
            if cash_ledger is null or not found then
                raise exception 'Active refund liability and mapped cash accounts are required' using errcode='23514';
            end if;
            insert into public.test_gst_refund_authorizations values(tenant,txid_current());
            insert into public.account_transactions
                (company_id,store_id,from_account_id,amount,payment_mode,reference,description,transaction_date)
            values(tenant,i.store_id,cash_account,o.amount,mode,reference,'Actual test GST refund',paid_on)
            returning id into tx;
            insert into public.gl_vouchers(company_id,voucher_date,description,source_type,source_id,payload_hash,created_by)
            values(tenant,paid_on,'Actual test GST refund ' || obligation::text,
                   'account_transaction',tx::text,
                   encode(sha256(convert_to(tx::text||obligation::text||paid_on::text||o.amount::text,'UTF8')),'hex'),
                   actor) returning id into voucher;
            insert into public.gl_lines(company_id,voucher_id,line_no,account_id,debit,credit)
                values(tenant,voucher,1,review.liability_account_id,o.amount,0),
                      (tenant,voucher,2,cash_ledger,0,o.amount);
            update public.account_transactions set cash_gl_voucher_id=voucher
                where company_id=tenant and id=tx;
            payout := gen_random_uuid();
            insert into public.test_gst_refund_payouts
                (id,company_id,obligation_id,transaction_id,voucher_id,account_id,paid_on,payment_mode,reference,notes,paid_by)
            values(payout,tenant,obligation,tx,voucher,cash_account,paid_on,mode,reference,notes,actor);
            update public.gl_vouchers set posted=true where company_id=tenant and id=voucher;
            delete from public.test_gst_refund_authorizations a
                where a.company_id=tenant and a.transaction_id=txid_current();
            return query select payout,tx,voucher,false;
        end $$;
        revoke all on function public.test_gst_settle_refund(uuid,uuid,uuid,uuid,date,text,text,text,text) from public;
        grant execute on function public.test_gst_settle_refund(uuid,uuid,uuid,uuid,date,text,text,text,text) to tenali_runtime;
    """)


def downgrade():
    raise NotImplementedError("Test GST refund evidence must not be discarded")
