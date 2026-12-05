"""Default-off, test-only partial payments of GST customer refund obligations."""
from alembic import op

revision = "107_test_gst_partial_refunds"
down_revision = "106_test_goods_sale_cogs"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        do $$ declare relation_name text; begin
            foreach relation_name in array array['companies','invoices','accounts','gl_accounts',
                'gl_vouchers','gl_lines','account_transactions','cash_gl_mappings',
                'test_gst_refund_obligations','test_gst_refund_payouts',
                'test_gst_refund_liability_reviews','test_gst_refund_allowlist',
                'test_gst_refund_review_allowlist','test_gst_collection_allowlist',
                'service_gl_policy_test_allowlist','accounting_period_locks'] loop
                if row_security_active(('public.' || relation_name)::regclass) then
                    raise exception 'Migration owner cannot safely inspect %', relation_name;
                end if;
            end loop;
        end $$;
        create table public.test_gst_partial_refund_allowlist (
            company_id uuid primary key references public.companies(id),
            reason text not null check(length(btrim(reason)) between 1 and 500)
        );
        revoke all on public.test_gst_partial_refund_allowlist from public,tenali_runtime;
        create table public.test_gst_partial_refund_payouts (
            id uuid primary key default gen_random_uuid(),
            company_id uuid not null references public.companies(id),
            obligation_id uuid not null,
            request_id uuid not null,
            amount numeric(14,2) not null check(amount>0 and amount<>'NaN'::numeric),
            transaction_id uuid not null references public.account_transactions(id),
            voucher_id uuid not null,
            account_id uuid not null references public.accounts(id),
            paid_on date not null,
            payment_mode text not null check(length(btrim(payment_mode)) between 1 and 50),
            reference text not null check(length(btrim(reference)) between 1 and 200),
            notes text not null check(length(btrim(notes)) between 1 and 1000),
            paid_by uuid not null references public.tenant_users(id),
            unique(company_id,id),
            unique(company_id,request_id),
            unique(company_id,transaction_id),
            unique(company_id,voucher_id),
            foreign key(company_id,obligation_id) references public.test_gst_refund_obligations(company_id,id),
            foreign key(company_id,voucher_id) references public.gl_vouchers(company_id,id)
        );
        create index test_gst_partial_refund_obligation_date
            on public.test_gst_partial_refund_payouts(company_id,obligation_id,paid_on);
        create index test_gst_refund_obligation_date
            on public.test_gst_refund_obligations(company_id,cancellation_date,id);
        alter table public.test_gst_partial_refund_payouts enable row level security;
        create policy test_gst_partial_refund_scope on public.test_gst_partial_refund_payouts
            to tenali_runtime using(company_id=public.tenali_current_company());
        revoke all on public.test_gst_partial_refund_payouts from public,tenali_runtime;
        grant select on public.test_gst_partial_refund_payouts to tenali_runtime;
        create trigger test_gst_partial_refund_immutable before update or delete
            on public.test_gst_partial_refund_payouts for each row
            execute function public.test_gst_refund_immutable();

        create function public.test_gst_partial_refund_guard() returns trigger
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        declare data jsonb := to_jsonb(NEW); tenant uuid := (data->>'company_id')::uuid;
        begin
            if TG_TABLE_NAME='test_gst_refund_payouts' then
                perform 1 from public.test_gst_refund_obligations
                    where company_id=tenant and id=(data->>'obligation_id')::uuid for update;
                if exists(select 1 from public.test_gst_partial_refund_payouts
                    where company_id=tenant and obligation_id=(data->>'obligation_id')::uuid) then
                    raise exception 'Whole payout is unavailable after a partial payout' using errcode='23514';
                end if;
            elsif TG_TABLE_NAME='gl_vouchers' and nullif(data->>'reversal_of','') is not null then
                if exists(select 1 from public.test_gst_partial_refund_payouts
                    where company_id=tenant and voucher_id=(data->>'reversal_of')::uuid) then
                    raise exception 'Test GST partial refund vouchers cannot be reversed' using errcode='23514';
                end if;
            elsif TG_TABLE_NAME='account_transactions' and nullif(data->>'reversal_of_transaction_id','') is not null then
                if exists(select 1 from public.test_gst_partial_refund_payouts
                    where company_id=tenant and transaction_id=(data->>'reversal_of_transaction_id')::uuid) then
                    raise exception 'Test GST partial refund payouts cannot be reversed' using errcode='23514';
                end if;
            end if;
            return NEW;
        end $$;
        revoke all on function public.test_gst_partial_refund_guard() from public,tenali_runtime;
        create trigger test_gst_partial_refund_full_guard before insert on public.test_gst_refund_payouts
            for each row execute function public.test_gst_partial_refund_guard();
        create trigger test_gst_partial_refund_voucher_guard before insert or update on public.gl_vouchers
            for each row execute function public.test_gst_partial_refund_guard();
        create trigger test_gst_partial_refund_transaction_guard before insert on public.account_transactions
            for each row execute function public.test_gst_partial_refund_guard();

        -- Preserve the existing cancellation verifier and only add the new payout evidence
        -- to its exclusive-liability-account collision check. Refuse an unexpected predecessor.
        do $$
        declare definition text; needle text; addition text;
        begin
            select pg_get_functiondef('public.test_gst_cancel_with_refunds(uuid,uuid,uuid,uuid,date,text,text)'::regprocedure)
                into definition;
            needle := E'and not exists(select 1 from public.test_gst_refund_payouts x\\n                         where x.company_id=l.company_id and x.voucher_id=l.voucher_id)';
            addition := needle || E'\\n                     and not exists(select 1 from public.test_gst_partial_refund_payouts x\\n                         where x.company_id=l.company_id and x.voucher_id=l.voucher_id)';
            if definition is null or position(needle in definition)=0
                or position(needle in replace(definition,needle,''))<>0 then
                raise exception 'Unexpected test GST cancellation verifier; refusing to alter it';
            end if;
            execute replace(definition,needle,addition);
        end $$;

        create function public.test_gst_record_partial_refund(
            tenant uuid, actor uuid, obligation uuid, request_key uuid, requested_amount numeric,
            cash_account uuid, paid_on date, mode text, reference text, notes text, confirmation text
        ) returns table(payout_id uuid, transaction_id uuid, voucher_id uuid, amount numeric, replayed boolean)
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        declare o public.test_gst_refund_obligations%rowtype;
                prior public.test_gst_partial_refund_payouts%rowtype;
                i public.invoices%rowtype; review public.test_gst_refund_liability_reviews%rowtype;
                already_paid numeric; cash_ledger uuid; tx uuid; voucher uuid; payout uuid;
        begin
            if tenant is null or actor is null or obligation is null or request_key is null
               or cash_account is null or paid_on is null or requested_amount is null
               or requested_amount='NaN'::numeric or requested_amount<=0
               or requested_amount>999999999999.99 or requested_amount<>trunc(requested_amount,2)
               or length(btrim(coalesce(mode,''))) not between 1 and 50
               or length(btrim(coalesce(reference,''))) not between 1 and 200
               or length(btrim(coalesce(notes,''))) not between 1 and 1000
               or confirmation is distinct from 'RECORD ACTUAL TEST PARTIAL REFUND' then
                raise exception 'Exact partial refund details are required' using errcode='23514';
            end if;
            perform public.test_gst_refund_lock_authorization(tenant,actor);
            perform 1 from public.test_gst_partial_refund_allowlist where company_id=tenant for share;
            if not found then
                raise exception 'Test partial refund allowlist is required' using errcode='42501';
            end if;
            select * into o from public.test_gst_refund_obligations
                where company_id=tenant and id=obligation for update;
            if not found then raise exception 'Test refund obligation not found' using errcode='23514'; end if;
            select * into prior from public.test_gst_partial_refund_payouts
                where company_id=tenant and request_id=request_key;
            if prior.id is not null then
                if prior.obligation_id is distinct from obligation or prior.amount is distinct from requested_amount
                   or prior.account_id is distinct from cash_account or prior.paid_on is distinct from paid_on
                   or prior.payment_mode is distinct from mode or prior.reference is distinct from reference
                   or prior.notes is distinct from notes or prior.paid_by is distinct from actor then
                    raise exception 'Partial refund request already has different details' using errcode='23505';
                end if;
                return query select prior.id,prior.transaction_id,prior.voucher_id,prior.amount,true;
                return;
            end if;
            if exists(select 1 from public.test_gst_refund_payouts
                where company_id=tenant and obligation_id=obligation) then
                raise exception 'Refund obligation was already paid in full' using errcode='23514';
            end if;
            select coalesce(sum(p.amount),0) into already_paid from public.test_gst_partial_refund_payouts p
                where p.company_id=tenant and p.obligation_id=obligation;
            if requested_amount>o.amount-already_paid then
                raise exception 'Partial refund exceeds the outstanding obligation' using errcode='23514';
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
            values(tenant,i.store_id,cash_account,requested_amount,mode,reference,'Actual test GST partial refund',paid_on)
            returning id into tx;
            insert into public.gl_vouchers(company_id,voucher_date,description,source_type,source_id,payload_hash,created_by)
            values(tenant,paid_on,'Actual test GST partial refund ' || obligation::text,
                   'account_transaction',tx::text,
                   encode(sha256(convert_to(tx::text||obligation::text||paid_on::text||requested_amount::text,'UTF8')),'hex'),
                   actor) returning id into voucher;
            insert into public.gl_lines(company_id,voucher_id,line_no,account_id,debit,credit)
                values(tenant,voucher,1,review.liability_account_id,requested_amount,0),
                      (tenant,voucher,2,cash_ledger,0,requested_amount);
            update public.account_transactions set cash_gl_voucher_id=voucher
                where company_id=tenant and id=tx;
            payout := gen_random_uuid();
            insert into public.test_gst_partial_refund_payouts
                (id,company_id,obligation_id,request_id,amount,transaction_id,voucher_id,account_id,paid_on,payment_mode,reference,notes,paid_by)
            values(payout,tenant,obligation,request_key,requested_amount,tx,voucher,cash_account,paid_on,mode,reference,notes,actor);
            update public.gl_vouchers set posted=true where company_id=tenant and id=voucher;
            delete from public.test_gst_refund_authorizations a
                where a.company_id=tenant and a.transaction_id=txid_current();
            return query select payout,tx,voucher,requested_amount,false;
        end $$;
        revoke all on function public.test_gst_record_partial_refund(uuid,uuid,uuid,uuid,numeric,uuid,date,text,text,text,text) from public;
        grant execute on function public.test_gst_record_partial_refund(uuid,uuid,uuid,uuid,numeric,uuid,date,text,text,text,text) to tenali_runtime;
    """)


def downgrade():
    raise NotImplementedError("Test GST partial refund evidence must not be discarded")
