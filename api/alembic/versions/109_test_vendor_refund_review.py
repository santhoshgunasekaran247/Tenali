"""Add gated test vendor refund receivables and actual whole receipts."""
from alembic import op

revision = "109_test_vendor_refund_review"
down_revision = "108_test_goods_sale_posting"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        do $$ declare relation_name text; begin
            foreach relation_name in array array['companies','purchases','purchase_payments',
                'test_purchase_gst_links','test_purchase_gst_payment_links',
                'service_gl_policy_test_allowlist','test_purchase_gst_payment_allowlist',
                'gl_accounts','cash_gl_mappings','tenant_users','tenant_memberships','tenant_sessions'] loop
                if row_security_active(('public.' || relation_name)::regclass) then
                    raise exception 'Migration owner cannot safely inspect %', relation_name;
                end if;
            end loop;
        end $$;
        create table public.test_vendor_refund_review_allowlist (
            company_id uuid primary key references public.companies(id),
            reason text not null check(length(btrim(reason)) between 1 and 500)
        );
        revoke all on public.test_vendor_refund_review_allowlist from public,tenali_runtime;

        create table public.test_vendor_refund_receivable_reviews (
            id uuid primary key default gen_random_uuid(),
            company_id uuid not null references public.companies(id),
            purchase_id uuid not null,
            receivable_account_id uuid not null,
            reviewed_by uuid not null references public.tenant_users(id),
            notes text not null check(length(btrim(notes)) between 1 and 1000),
            state text not null default 'review_only' check(state='review_only'),
            created_at timestamptz not null default now(),
            foreign key(company_id,purchase_id)
                references public.test_purchase_gst_links(company_id,purchase_id),
            foreign key(company_id,receivable_account_id)
                references public.gl_accounts(company_id,id)
        );
        alter table public.test_vendor_refund_receivable_reviews enable row level security;
        create policy test_vendor_refund_review_scope on public.test_vendor_refund_receivable_reviews
            to tenali_runtime using (
                company_id=public.tenali_current_company()
                and public.borrowing_gl_review_authorized(company_id,
                    nullif(current_setting('app.actor_user_id',true),'')::uuid)
            ) with check (
                company_id=public.tenali_current_company()
                and public.borrowing_gl_review_authorized(company_id,
                    nullif(current_setting('app.actor_user_id',true),'')::uuid)
            );
        revoke all on public.test_vendor_refund_receivable_reviews from public,tenali_runtime;
        grant select,insert on public.test_vendor_refund_receivable_reviews to tenali_runtime;

        create function public.test_vendor_refund_review_guard() returns trigger
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        declare linked public.test_purchase_gst_links%rowtype;
        begin
            if TG_OP <> 'INSERT' then
                raise exception 'Vendor refund reviews are immutable' using errcode='23514';
            end if;
            if current_setting('transaction_isolation') <> 'read committed'
               or public.borrowing_gl_review_authorized(NEW.company_id,NEW.reviewed_by) is distinct from true then
                raise exception 'Vendor refund review requires a verified tenant reviewer' using errcode='42501';
            end if;
            perform pg_advisory_xact_lock(hashtextextended('gl-period:' || NEW.company_id::text,0));
            perform 1 from public.test_vendor_refund_review_allowlist
                where company_id=NEW.company_id for share;
            if not found then
                raise exception 'Vendor refund review requires an allowlisted test tenant' using errcode='42501';
            end if;
            perform 1 from public.test_purchase_gst_payment_allowlist
                where company_id=NEW.company_id for share;
            perform 1 from public.service_gl_policy_test_allowlist
                where company_id=NEW.company_id for share;
            perform 1 from public.companies where id=NEW.company_id for share;
            if public.borrowing_gl_review_authorized(NEW.company_id,NEW.reviewed_by) is distinct from true
               or public.test_purchase_gst_payment_authorized(NEW.company_id) is distinct from true then
                raise exception 'Current reviewer and purchase payment test gates are required' using errcode='42501';
            end if;
            select * into linked from public.test_purchase_gst_links
                where company_id=NEW.company_id and purchase_id=NEW.purchase_id;
            perform 1 from public.purchases where company_id=NEW.company_id
                and id=NEW.purchase_id and status='POSTED' for update;
            if linked.purchase_id is null or not found then
                raise exception 'A posted tenant test GST purchase is required' using errcode='23514';
            end if;
            perform public.test_purchase_gst_payment_assert_purchase(NEW.company_id,NEW.purchase_id);
            if not exists(select 1 from public.purchase_payments where company_id=NEW.company_id
                          and purchase_id=NEW.purchase_id and reversed_at is null) then
                raise exception 'A currently paid test GST purchase is required' using errcode='23514';
            end if;
            perform 1 from public.gl_accounts where company_id=NEW.company_id
                and id=NEW.receivable_account_id for share;
            if not exists(select 1 from public.gl_accounts where company_id=NEW.company_id
                          and id=NEW.receivable_account_id and account_type='asset' and is_active)
               or NEW.receivable_account_id=any(array_remove(array[
                   linked.payable_account_id,linked.expense_account_id,linked.cgst_account_id,
                   linked.sgst_account_id,linked.igst_account_id],null))
               or exists(select 1 from public.cash_gl_mappings
                         where company_id=NEW.company_id and ledger_account_id=NEW.receivable_account_id) then
                raise exception 'A distinct active non-cash tenant asset account is required' using errcode='23514';
            end if;
            NEW.created_at := clock_timestamp();
            return NEW;
        end $$;
        revoke all on function public.test_vendor_refund_review_guard() from public,tenali_runtime;
        create trigger test_vendor_refund_review_guard before insert or update or delete
            on public.test_vendor_refund_receivable_reviews for each row
            execute function public.test_vendor_refund_review_guard();
    """)

    op.execute("""
        do $$ begin
            if exists(select 1 from public.gl_vouchers where source_type='test_vendor_refund_receivable') then
                raise exception 'Reserved vendor refund voucher source already exists';
            end if;
        end $$;
        create table public.test_vendor_refund_allowlist (
            company_id uuid primary key references public.companies(id),
            reason text not null check(length(btrim(reason)) between 1 and 500)
        );
        revoke all on public.test_vendor_refund_allowlist from public,tenali_runtime;
        create table public.test_vendor_refund_receivables (
            id uuid primary key default gen_random_uuid(),
            company_id uuid not null references public.companies(id),
            purchase_id uuid not null,
            payment_id uuid not null references public.purchase_payments(id),
            payment_transaction_id uuid not null references public.account_transactions(id),
            review_id uuid not null references public.test_vendor_refund_receivable_reviews(id),
            voucher_id uuid not null,
            cancellation_date date not null,
            amount numeric(14,2) not null check(amount>0 and amount<>'NaN'::numeric),
            unique(company_id,id),
            unique(company_id,payment_id),
            unique(company_id,voucher_id),
            foreign key(company_id,purchase_id) references public.test_purchase_gst_links(company_id,purchase_id),
            foreign key(company_id,voucher_id) references public.gl_vouchers(company_id,id)
        );
        create table public.test_vendor_refund_receipts (
            id uuid primary key default gen_random_uuid(),
            company_id uuid not null references public.companies(id),
            receivable_id uuid not null,
            transaction_id uuid not null references public.account_transactions(id),
            voucher_id uuid not null,
            account_id uuid not null references public.accounts(id),
            received_on date not null,
            payment_mode text not null check(length(btrim(payment_mode)) between 1 and 50),
            reference text not null check(length(btrim(reference)) between 1 and 200),
            notes text not null check(length(btrim(notes)) between 1 and 1000),
            received_by uuid not null references public.tenant_users(id),
            unique(company_id,receivable_id),
            unique(company_id,transaction_id),
            unique(company_id,voucher_id),
            foreign key(company_id,receivable_id) references public.test_vendor_refund_receivables(company_id,id),
            foreign key(company_id,voucher_id) references public.gl_vouchers(company_id,id)
        );
        alter table public.test_vendor_refund_receivables enable row level security;
        alter table public.test_vendor_refund_receipts enable row level security;
        create policy test_vendor_refund_receivable_scope on public.test_vendor_refund_receivables
            to tenali_runtime using(company_id=public.tenali_current_company());
        create policy test_vendor_refund_receipt_scope on public.test_vendor_refund_receipts
            to tenali_runtime using(company_id=public.tenali_current_company());
        revoke all on public.test_vendor_refund_receivables,public.test_vendor_refund_receipts from public,tenali_runtime;
        grant select on public.test_vendor_refund_receivables,public.test_vendor_refund_receipts to tenali_runtime;
        create function public.test_vendor_refund_immutable() returns trigger language plpgsql as $$
        begin
            raise exception 'Vendor refund evidence is immutable' using errcode='23514';
        end $$;
        create trigger test_vendor_refund_receivable_immutable before update or delete
            on public.test_vendor_refund_receivables for each row execute function public.test_vendor_refund_immutable();
        create trigger test_vendor_refund_receipt_immutable before update or delete
            on public.test_vendor_refund_receipts for each row execute function public.test_vendor_refund_immutable();
        create table public.test_vendor_refund_authorizations (
            company_id uuid not null,
            transaction_id bigint not null,
            primary key(company_id,transaction_id)
        );
        revoke all on public.test_vendor_refund_authorizations from public,tenali_runtime;
        create function public.test_vendor_refund_guard() returns trigger
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        declare tenant uuid; authorized boolean; data jsonb;
        begin
            data := case when TG_OP='DELETE' then to_jsonb(OLD) else to_jsonb(NEW) end;
            tenant := (data->>'company_id')::uuid;
            authorized := exists(select 1 from public.test_vendor_refund_authorizations
                where company_id=tenant and transaction_id=txid_current());
            if TG_TABLE_NAME='gl_vouchers' then
                if data->>'source_type'='test_vendor_refund_receivable' and not authorized then
                    raise exception 'Vendor refund receivable requires protected posting' using errcode='23514';
                end if;
                if nullif(data->>'reversal_of','') is not null and (
                    exists(select 1 from public.test_vendor_refund_receivables r
                        where r.company_id=tenant and r.voucher_id=(data->>'reversal_of')::uuid)
                    or exists(select 1 from public.test_vendor_refund_receipts r
                        where r.company_id=tenant and r.voucher_id=(data->>'reversal_of')::uuid)
                ) then raise exception 'Vendor refund vouchers cannot be reversed' using errcode='23514'; end if;
            elsif TG_TABLE_NAME='gl_lines' then
                perform 1 from public.gl_accounts where company_id=tenant
                    and id=(data->>'account_id')::uuid for key share;
                if not authorized and exists(
                    select 1 from public.test_vendor_refund_receivables r
                    join public.test_vendor_refund_receivable_reviews review
                      on review.company_id=r.company_id and review.id=r.review_id
                    where r.company_id=tenant and review.receivable_account_id=(data->>'account_id')::uuid
                ) then raise exception 'Vendor refund receivable ledger is reserved' using errcode='23514'; end if;
            elsif TG_TABLE_NAME='account_transactions' and TG_OP='INSERT'
                  and nullif(data->>'reversal_of_transaction_id','') is not null and exists(
                    select 1 from public.test_vendor_refund_receipts r where r.company_id=tenant
                      and r.transaction_id=(data->>'reversal_of_transaction_id')::uuid
                ) then raise exception 'Vendor refund receipts cannot be reversed' using errcode='23514';
            end if;
            if TG_OP='DELETE' then return OLD; end if;
            return NEW;
        end $$;
        revoke all on function public.test_vendor_refund_guard() from public,tenali_runtime;
        create trigger test_vendor_refund_voucher_guard before insert or update or delete on public.gl_vouchers
            for each row execute function public.test_vendor_refund_guard();
        create trigger test_vendor_refund_line_guard before insert or update or delete on public.gl_lines
            for each row execute function public.test_vendor_refund_guard();
        create trigger test_vendor_refund_transaction_guard before insert on public.account_transactions
            for each row execute function public.test_vendor_refund_guard();

        create function public.test_vendor_refund_authorize(tenant uuid, actor uuid) returns void
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        begin
            perform pg_advisory_xact_lock(hashtextextended('gl-period:' || tenant::text,0));
            perform 1 from public.test_vendor_refund_allowlist where company_id=tenant for share;
            if not found then raise exception 'Vendor refund test allowlist required' using errcode='42501'; end if;
            perform 1 from public.test_vendor_refund_review_allowlist where company_id=tenant for share;
            if not found then raise exception 'Vendor refund review allowlist required' using errcode='42501'; end if;
            perform 1 from public.test_purchase_gst_payment_allowlist where company_id=tenant for share;
            perform 1 from public.service_gl_policy_test_allowlist where company_id=tenant for share;
            perform 1 from public.companies where id=tenant for share;
            if current_setting('transaction_isolation')<>'read committed'
               or public.test_purchase_gst_payment_authorized(tenant) is distinct from true
               or public.borrowing_gl_review_authorized(tenant,actor) is distinct from true then
                raise exception 'Verified reviewer and test purchase gates are required' using errcode='42501';
            end if;
        end $$;
        revoke all on function public.test_vendor_refund_authorize(uuid,uuid) from public,tenali_runtime;
    """)

    op.execute("""
        create function public.test_vendor_refund_purchase_valid(tenant uuid, purchase uuid) returns boolean
        language sql security definer set search_path=pg_catalog,public,pg_temp as $$
            select exists(select 1 from public.test_vendor_refund_receivables
                          where company_id=tenant and purchase_id=purchase)
              and not exists(
                select 1 from public.purchase_payments p
                join public.purchases doc on doc.company_id=p.company_id and doc.id=p.purchase_id
                left join public.test_vendor_refund_receivables r
                  on r.company_id=p.company_id and r.payment_id=p.id
                left join public.test_purchase_gst_payment_links payment_link
                  on payment_link.company_id=p.company_id and payment_link.payment_id=p.id
                left join public.test_purchase_gst_links purchase_link
                  on purchase_link.company_id=p.company_id and purchase_link.purchase_id=p.purchase_id
                left join public.test_vendor_refund_receivable_reviews review
                  on review.company_id=r.company_id and review.id=r.review_id
                left join public.gl_vouchers v on v.company_id=r.company_id and v.id=r.voucher_id
                where p.company_id=tenant and p.purchase_id=purchase and p.reversed_at is null and (
                    doc.status is distinct from 'CANCELLED'
                    or r.id is null or r.purchase_id is distinct from purchase or r.amount is distinct from p.amount
                    or r.cancellation_date is distinct from doc.cancelled_at or p.payment_date>doc.cancelled_at
                    or r.payment_transaction_id is distinct from payment_link.transaction_id
                    or review.id is null or review.purchase_id is distinct from purchase
                    or purchase_link.purchase_id is null or v.id is null or not v.posted
                    or v.source_type is distinct from 'test_vendor_refund_receivable'
                    or v.source_id is distinct from r.id::text or v.voucher_date is distinct from doc.cancelled_at
                    or v.reversal_of is not null
                    or (select count(*) from public.gl_lines l where l.company_id=tenant and l.voucher_id=v.id)<>2
                    or not exists(select 1 from public.gl_lines l where l.company_id=tenant and l.voucher_id=v.id
                        and l.account_id=review.receivable_account_id and l.debit=r.amount and l.credit=0)
                    or not exists(select 1 from public.gl_lines l where l.company_id=tenant and l.voucher_id=v.id
                        and l.account_id=purchase_link.payable_account_id and l.credit=r.amount and l.debit=0)
                ))
              and not exists(
                select 1 from public.test_vendor_refund_receivables r
                left join public.purchase_payments p on p.company_id=r.company_id
                    and p.id=r.payment_id and p.purchase_id=r.purchase_id
                where r.company_id=tenant and r.purchase_id=purchase
                  and (p.id is null or p.reversed_at is not null))
        $$;
        revoke all on function public.test_vendor_refund_purchase_valid(uuid,uuid) from public,tenali_runtime;

        do $$ declare definition text; needle text; replacement text; begin
            select pg_get_functiondef('public.test_purchase_gst_immutable()'::regprocedure) into definition;
            needle := E'and (p.reversed_at is null or t.id is null or t.transaction_date>NEW.cancelled_at)';
            replacement := E'and ((p.reversed_at is null and not exists(\\n'
                || E'    select 1 from public.test_vendor_refund_receivables r\\n'
                || E'    where r.company_id=p.company_id and r.payment_id=p.id\\n'
                || E'      and r.purchase_id=OLD.id and r.amount=p.amount\\n'
                || E'      and r.cancellation_date=NEW.cancelled_at))\\n'
                || E'  or (p.reversed_at is not null and (t.id is null or t.transaction_date>NEW.cancelled_at)))';
            if length(definition)-length(replace(definition,needle,''))<>length(needle) then
                raise exception 'Unexpected purchase GST cancellation guard definition';
            end if;
            execute replace(definition,needle,replacement);
            select pg_get_functiondef('public.test_purchase_gst_payment_assert_purchase(uuid,uuid)'::regprocedure) into definition;
            needle := E'(p.status=\\'CANCELLED\\' and paid<>0)';
            replacement := E'(p.status=\\'CANCELLED\\' and paid<>0 and not public.test_vendor_refund_purchase_valid(tenant,purchase))';
            if length(definition)-length(replace(definition,needle,''))<>length(needle) then
                raise exception 'Unexpected purchase GST payment assertion definition';
            end if;
            execute replace(definition,needle,replacement);
        end $$;
    """)

    op.execute("""
        create function public.test_vendor_cancel_with_refunds(
            tenant uuid, actor uuid, purchase uuid, review uuid, cancellation_date date, reason text,
            confirmation text
        ) returns table(receivable_id uuid, payment_id uuid, amount numeric, replayed boolean)
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        declare doc public.purchases%rowtype;
                linked public.test_purchase_gst_links%rowtype;
                approval public.test_vendor_refund_receivable_reviews%rowtype;
                payment_row record; cancellation_voucher uuid; receivable uuid; voucher uuid;
        begin
            if tenant is null or purchase is null or review is null or cancellation_date is null
               or length(btrim(coalesce(reason,''))) not between 1 and 1000
               or confirmation is distinct from 'CREATE TEST VENDOR REFUND RECEIVABLES' then
                raise exception 'Explicit vendor refund cancellation details are required' using errcode='23514';
            end if;
            perform public.test_vendor_refund_authorize(tenant,actor);
            select * into doc from public.purchases where company_id=tenant and id=purchase for update;
            if not found then raise exception 'Test GST purchase not found' using errcode='23514'; end if;
            if doc.status='CANCELLED' then
                if doc.cancelled_at is distinct from cancellation_date or doc.cancellation_reason is distinct from reason
                   or not exists(select 1 from public.test_vendor_refund_receivables r
                                 where r.company_id=tenant and r.purchase_id=purchase)
                   or exists(select 1 from public.test_vendor_refund_receivables r
                             where r.company_id=tenant and r.purchase_id=purchase and r.review_id<>review) then
                    raise exception 'Cancellation already recorded with different details' using errcode='23505';
                end if;
                perform public.test_purchase_gst_payment_assert_purchase(tenant,purchase);
                return query select r.id,r.payment_id,r.amount,true from public.test_vendor_refund_receivables r
                    where r.company_id=tenant and r.purchase_id=purchase order by r.payment_id;
                return;
            end if;
            if doc.status<>'POSTED' or cancellation_date<doc.purchase_date or cancellation_date>current_date
               or exists(select 1 from public.accounting_period_locks
                         where company_id=tenant and is_active and cancellation_date between period_start and period_end)
               or exists(select 1 from public.purchase_payments pay
                         left join public.account_transactions t
                           on t.company_id=pay.company_id and t.id=pay.reversed_by_transaction_id
                         where pay.company_id=tenant and pay.purchase_id=purchase
                           and (pay.payment_date>cancellation_date or t.transaction_date>cancellation_date)) then
                raise exception 'Cancellation date or period is invalid' using errcode='23514';
            end if;
            select * into linked from public.test_purchase_gst_links where company_id=tenant and purchase_id=purchase;
            select * into approval from public.test_vendor_refund_receivable_reviews
                where company_id=tenant and id=review;
            if linked.purchase_id is null or approval.id is null or approval.purchase_id<>purchase then
                raise exception 'Matching reviewed test purchase refund account is required' using errcode='23514';
            end if;
            perform 1 from public.gl_accounts where company_id=tenant and id=approval.receivable_account_id for update;
            if not exists(select 1 from public.gl_accounts where company_id=tenant
                          and id=approval.receivable_account_id and is_active and account_type='asset')
               or approval.receivable_account_id=any(array_remove(array[
                   linked.payable_account_id,linked.expense_account_id,linked.cgst_account_id,
                   linked.sgst_account_id,linked.igst_account_id],null))
               or exists(select 1 from public.cash_gl_mappings
                         where company_id=tenant and ledger_account_id=approval.receivable_account_id)
               or exists(select 1 from public.gl_lines l
                   where l.company_id=tenant and l.account_id=approval.receivable_account_id
                     and not exists(select 1 from public.test_vendor_refund_receivables r
                         where r.company_id=l.company_id and r.voucher_id=l.voucher_id)
                     and not exists(select 1 from public.test_vendor_refund_receipts r
                         where r.company_id=l.company_id and r.voucher_id=l.voucher_id)) then
                raise exception 'Vendor refund receivable ledger is inactive or has unrelated postings' using errcode='23514';
            end if;
            perform public.test_purchase_gst_payment_assert_purchase(tenant,purchase);
            if not exists(select 1 from public.purchase_payments
                    where company_id=tenant and purchase_id=purchase and reversed_at is null) then
                raise exception 'A currently paid test GST purchase is required' using errcode='23514';
            end if;
            insert into public.test_vendor_refund_authorizations values(tenant,txid_current());
            insert into public.gl_vouchers(company_id,voucher_date,description,source_type,source_id,payload_hash,reversal_of,created_by)
            values(tenant,cancellation_date,'Cancelled test GST service purchase ' || purchase::text,
                   'test_purchase_gst_cancellation',purchase::text,
                   encode(sha256(convert_to(purchase::text||cancellation_date::text||reason||review::text,'UTF8')),'hex'),
                   linked.voucher_id,actor)
            returning id into cancellation_voucher;
            insert into public.gl_lines(company_id,voucher_id,line_no,account_id,debit,credit)
                select tenant,cancellation_voucher,line_no,account_id,credit,debit from public.gl_lines
                where company_id=tenant and voucher_id=linked.voucher_id order by line_no;
            update public.gl_vouchers set posted=true where company_id=tenant and id=cancellation_voucher;
            for payment_row in select pay.id,pay.amount,payment_link.transaction_id
                from public.purchase_payments pay join public.test_purchase_gst_payment_links payment_link
                  on payment_link.company_id=pay.company_id and payment_link.payment_id=pay.id
                where pay.company_id=tenant and pay.purchase_id=purchase and pay.reversed_at is null order by pay.id
            loop
                receivable := gen_random_uuid();
                insert into public.gl_vouchers(company_id,voucher_date,description,source_type,source_id,payload_hash,created_by)
                values(tenant,cancellation_date,'Test GST vendor refund receivable ' || receivable::text,
                       'test_vendor_refund_receivable',receivable::text,
                       encode(sha256(convert_to(receivable::text||payment_row.amount::text||review::text,'UTF8')),'hex'),actor)
                returning id into voucher;
                insert into public.test_vendor_refund_receivables
                    (id,company_id,purchase_id,payment_id,payment_transaction_id,review_id,voucher_id,cancellation_date,amount)
                values(receivable,tenant,purchase,payment_row.id,payment_row.transaction_id,review,voucher,cancellation_date,payment_row.amount);
                insert into public.gl_lines(company_id,voucher_id,line_no,account_id,debit,credit)
                    values(tenant,voucher,1,approval.receivable_account_id,payment_row.amount,0),
                          (tenant,voucher,2,linked.payable_account_id,0,payment_row.amount);
                update public.gl_vouchers set posted=true where company_id=tenant and id=voucher;
            end loop;
            update public.purchases set status='CANCELLED',cancelled_at=cancellation_date,cancellation_reason=reason
                where company_id=tenant and id=purchase;
            perform public.test_purchase_gst_payment_assert_purchase(tenant,purchase);
            delete from public.test_vendor_refund_authorizations a
                where a.company_id=tenant and a.transaction_id=txid_current();
            return query select r.id,r.payment_id,r.amount,false from public.test_vendor_refund_receivables r
                where r.company_id=tenant and r.purchase_id=purchase order by r.payment_id;
        end $$;
        revoke all on function public.test_vendor_cancel_with_refunds(uuid,uuid,uuid,uuid,date,text,text) from public;
        grant execute on function public.test_vendor_cancel_with_refunds(uuid,uuid,uuid,uuid,date,text,text) to tenali_runtime;
    """)

    op.execute("""
        create function public.test_vendor_record_refund_receipt(
            tenant uuid, actor uuid, receivable uuid, cash_account uuid, received_on date,
            mode text, reference text, notes text, confirmation text
        ) returns table(receipt_id uuid, transaction_id uuid, voucher_id uuid, replayed boolean)
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        declare r public.test_vendor_refund_receivables%rowtype;
                prior public.test_vendor_refund_receipts%rowtype;
                doc public.purchases%rowtype; review public.test_vendor_refund_receivable_reviews%rowtype;
                cash_ledger uuid; tx uuid; voucher uuid; receipt uuid;
        begin
            if tenant is null or receivable is null or cash_account is null or received_on is null
               or length(btrim(coalesce(mode,''))) not between 1 and 50
               or length(btrim(coalesce(reference,''))) not between 1 and 200
               or length(btrim(coalesce(notes,''))) not between 1 and 1000
               or confirmation is distinct from 'RECORD ACTUAL TEST VENDOR REFUND' then
                raise exception 'Explicit actual vendor refund details are required' using errcode='23514';
            end if;
            perform public.test_vendor_refund_authorize(tenant,actor);
            select * into r from public.test_vendor_refund_receivables
                where company_id=tenant and id=receivable for update;
            if not found then raise exception 'Vendor refund receivable not found' using errcode='23514'; end if;
            select * into prior from public.test_vendor_refund_receipts
                where company_id=tenant and receivable_id=receivable;
            if prior.id is not null then
                if prior.account_id is distinct from cash_account or prior.received_on is distinct from received_on
                   or prior.payment_mode is distinct from mode or prior.reference is distinct from reference
                   or prior.notes is distinct from notes or prior.received_by is distinct from actor then
                    raise exception 'Vendor refund already received with different details' using errcode='23505';
                end if;
                return query select prior.id,prior.transaction_id,prior.voucher_id,true;
                return;
            end if;
            select * into doc from public.purchases where company_id=tenant and id=r.purchase_id for update;
            select * into review from public.test_vendor_refund_receivable_reviews where company_id=tenant and id=r.review_id;
            if doc.id is null or doc.status<>'CANCELLED' or doc.cancelled_at is distinct from r.cancellation_date
               or review.id is null or received_on<r.cancellation_date or received_on>current_date
               or exists(select 1 from public.accounting_period_locks
                         where company_id=tenant and is_active and received_on between period_start and period_end) then
                raise exception 'Vendor refund receipt date or period is invalid' using errcode='23514';
            end if;
            perform public.test_purchase_gst_payment_assert_purchase(tenant,doc.id);
            select m.ledger_account_id into cash_ledger from public.cash_gl_mappings m
                join public.accounts a on a.company_id=m.company_id and a.id=m.account_id
                join public.gl_accounts g on g.company_id=m.company_id and g.id=m.ledger_account_id
                where m.company_id=tenant and m.account_id=cash_account and a.is_active
                  and a.account_type in ('cash','bank') and a.party_id is null and a.opening_balance=0
                  and g.is_active and g.account_type='asset' for share of a,g,m;
            perform 1 from public.gl_accounts where company_id=tenant and id=review.receivable_account_id
                and is_active and account_type='asset' for share;
            if cash_ledger is null or not found or cash_ledger=review.receivable_account_id then
                raise exception 'Active refund receivable and distinct mapped cash accounts are required' using errcode='23514';
            end if;
            insert into public.test_vendor_refund_authorizations values(tenant,txid_current());
            insert into public.account_transactions
                (company_id,store_id,to_account_id,amount,payment_mode,reference,description,transaction_date)
            values(tenant,doc.store_id,cash_account,r.amount,mode,reference,'Actual test GST vendor refund',received_on)
            returning id into tx;
            insert into public.gl_vouchers(company_id,voucher_date,description,source_type,source_id,payload_hash,created_by)
            values(tenant,received_on,'Actual test GST vendor refund ' || receivable::text,
                   'account_transaction',tx::text,
                   encode(sha256(convert_to(tx::text||receivable::text||received_on::text||r.amount::text,'UTF8')),'hex'),
                   actor) returning id into voucher;
            insert into public.gl_lines(company_id,voucher_id,line_no,account_id,debit,credit)
                values(tenant,voucher,1,cash_ledger,r.amount,0),
                      (tenant,voucher,2,review.receivable_account_id,0,r.amount);
            update public.account_transactions set cash_gl_voucher_id=voucher where company_id=tenant and id=tx;
            receipt := gen_random_uuid();
            insert into public.test_vendor_refund_receipts
                (id,company_id,receivable_id,transaction_id,voucher_id,account_id,received_on,payment_mode,reference,notes,received_by)
            values(receipt,tenant,receivable,tx,voucher,cash_account,received_on,mode,reference,notes,actor);
            update public.gl_vouchers set posted=true where company_id=tenant and id=voucher;
            delete from public.test_vendor_refund_authorizations a
                where a.company_id=tenant and a.transaction_id=txid_current();
            return query select receipt,tx,voucher,false;
        end $$;
        revoke all on function public.test_vendor_record_refund_receipt(uuid,uuid,uuid,uuid,date,text,text,text,text) from public;
        grant execute on function public.test_vendor_record_refund_receipt(uuid,uuid,uuid,uuid,date,text,text,text,text) to tenali_runtime;
    """)


def downgrade():
    raise NotImplementedError("Vendor refund review evidence must not be discarded")
