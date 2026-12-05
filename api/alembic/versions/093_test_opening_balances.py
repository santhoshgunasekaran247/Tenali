"""Post explicitly reviewed opening vouchers for clean allowlisted test tenants."""
from alembic import op

revision = "093_test_opening_balances"
down_revision = "092_sales_gst_mapping_review"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        do $$ begin
            if row_security_active('public.gl_vouchers'::regclass) then
                raise exception 'Migration owner cannot safely inspect all ledger vouchers';
            end if;
            if exists(select 1 from public.gl_vouchers where source_type='test_opening_balance') then
                raise exception 'Reserved test opening source already exists; reconcile before migrating';
            end if;
        end $$;
        create table public.test_opening_balances (
            company_id uuid primary key references public.companies(id),
            voucher_id uuid not null,
            opening_date date not null,
            normalized_lines jsonb not null,
            reviewed_by uuid not null references public.tenant_users(id),
            created_at timestamptz not null default now(),
            unique(company_id,voucher_id),
            foreign key(company_id,voucher_id) references public.gl_vouchers(company_id,id)
        );
        alter table public.test_opening_balances enable row level security;
        revoke all on public.test_opening_balances from public,tenali_runtime;

        create function public.test_opening_balance_immutable() returns trigger
        language plpgsql as $$
        begin
            raise exception 'Test opening balances are immutable' using errcode='23514';
        end $$;
        create trigger test_opening_balance_immutable before update or delete
            on public.test_opening_balances for each row
            execute function public.test_opening_balance_immutable();

        create function public.test_opening_voucher_fence() returns trigger
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        declare current_voucher public.gl_vouchers%rowtype;
        begin
            select * into current_voucher from public.gl_vouchers
                where company_id=NEW.company_id and id=NEW.id;
            if current_voucher.source_type='test_opening_balance'
               and not exists(select 1 from public.test_opening_balances b
                   where b.company_id=current_voucher.company_id and b.voucher_id=current_voucher.id
                     and current_voucher.source_id='opening' and current_voucher.posted
                     and current_voucher.reversal_of is null
                     and b.opening_date=current_voucher.voucher_date) then
                raise exception 'Test opening voucher requires a matching opening record' using errcode='23514';
            end if;
            if current_voucher.reversal_of is not null
               and exists(select 1 from public.test_opening_balances b
                   where b.company_id=current_voucher.company_id
                     and b.voucher_id=current_voucher.reversal_of) then
                raise exception 'Test opening vouchers cannot be reversed' using errcode='23514';
            end if;
            if exists(select 1 from public.test_opening_balances b
                where b.company_id=current_voucher.company_id
                  and current_voucher.voucher_date < b.opening_date) then
                raise exception 'Voucher cannot predate the test opening' using errcode='23514';
            end if;
            return null;
        end $$;
        create constraint trigger test_opening_voucher_fence
            after insert or update on public.gl_vouchers deferrable initially deferred
            for each row execute function public.test_opening_voucher_fence();

        create function public.test_post_opening_balance(
            tenant uuid, reviewer uuid, opening_day date, input_lines jsonb, confirmation text
        ) returns table(voucher_id uuid, replayed boolean)
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        declare
            item jsonb; account uuid; debit_value numeric; credit_value numeric;
            accounts uuid[] := array[]::uuid[]; normalized jsonb := '[]'::jsonb;
            total_debit numeric := 0; total_credit numeric := 0; existing public.test_opening_balances%rowtype;
            new_voucher uuid; line_number integer := 0;
        begin
            if tenant is null or current_setting('transaction_isolation') <> 'read committed' then
                raise exception 'Test opening requires a tenant and READ COMMITTED isolation' using errcode='23514';
            end if;
            perform pg_advisory_xact_lock(hashtextextended('gl-period:' || tenant::text,0));
            if public.borrowing_gl_review_authorized(tenant,reviewer) is distinct from true then
                raise exception 'A verified tenant owner or administrator is required' using errcode='42501';
            end if;
            perform 1 from public.service_gl_policy_test_allowlist where company_id=tenant for share;
            if not found then
                raise exception 'Tenant is not allowlisted for testing' using errcode='42501';
            end if;
            perform 1 from public.companies where id=tenant for update;
            if not found then
                raise exception 'Test opening tenant not found' using errcode='23514';
            end if;
            if confirmation is distinct from 'POST TEST OPENING ONLY' or opening_day is null
               or jsonb_typeof(input_lines) is distinct from 'array' then
                raise exception 'Explicit test opening confirmation, date and lines are required' using errcode='23514';
            end if;
            if jsonb_array_length(input_lines) not between 2 and 500 then
                raise exception 'Test opening requires between 2 and 500 lines' using errcode='23514';
            end if;
            for item in select value from jsonb_array_elements(input_lines) loop
                if jsonb_typeof(item) is distinct from 'object'
                   or (select count(*) from jsonb_object_keys(item)) <> 3
                   or not item ?& array['account_id','debit','credit']
                   or jsonb_typeof(item->'account_id') is distinct from 'string'
                   or jsonb_typeof(item->'debit') is distinct from 'string'
                   or jsonb_typeof(item->'credit') is distinct from 'string'
                   or item->>'debit' !~ '^(0|[1-9][0-9]{0,11})(\\.[0-9]{1,2})?$'
                   or item->>'credit' !~ '^(0|[1-9][0-9]{0,11})(\\.[0-9]{1,2})?$' then
                    raise exception 'Invalid test opening line' using errcode='23514';
                end if;
                account := (item->>'account_id')::uuid;
                debit_value := (item->>'debit')::numeric;
                credit_value := (item->>'credit')::numeric;
                if account=any(accounts) or (debit_value > 0) = (credit_value > 0) then
                    raise exception 'Opening accounts must be distinct with exactly one positive side'
                        using errcode='23514';
                end if;
                accounts := array_append(accounts,account);
                normalized := normalized || jsonb_build_array(jsonb_build_object(
                    'account_id',account::text, 'debit',debit_value::numeric(14,2)::text,
                    'credit',credit_value::numeric(14,2)::text));
                total_debit := total_debit + debit_value;
                total_credit := total_credit + credit_value;
            end loop;
            if total_debit <> total_credit then
                raise exception 'Opening balances must balance' using errcode='23514';
            end if;
            select * into existing from public.test_opening_balances where company_id=tenant;
            if found then
                if existing.opening_date is distinct from opening_day
                   or existing.normalized_lines is distinct from normalized then
                    raise exception 'A different test opening already exists' using errcode='23505';
                end if;
                return query select existing.voucher_id,true;
                return;
            end if;
            if opening_day > current_date then
                raise exception 'Test opening cannot be future dated' using errcode='23514';
            end if;
            if exists(select 1 from public.gl_vouchers where company_id=tenant)
               or exists(select 1 from public.invoices where company_id=tenant)
               or exists(select 1 from public.purchases where company_id=tenant)
               or exists(select 1 from public.account_transactions where company_id=tenant)
               or exists(select 1 from public.receivables where company_id=tenant)
               or exists(select 1 from public.borrowings where company_id=tenant)
               or exists(select 1 from public.stock_movements where company_id=tenant)
               or exists(select 1 from public.stock_balances where company_id=tenant and quantity<>0)
               or exists(select 1 from public.deleted_records where company_id=tenant) then
                raise exception 'Test opening requires a clean tenant without financial history' using errcode='23514';
            end if;
            if exists(select 1 from public.accounting_period_locks
                where company_id=tenant and is_active and opening_day between period_start and period_end) then
                raise exception 'Accounting period is closed' using errcode='23514';
            end if;
            perform 1 from public.gl_accounts where company_id=tenant and id=any(accounts) order by id for share;
            if (select count(*) from public.gl_accounts where company_id=tenant and id=any(accounts)
                and is_active and account_type in ('asset','liability','equity')) <> cardinality(accounts) then
                raise exception 'Opening requires active tenant balance-sheet accounts' using errcode='23514';
            end if;
            insert into public.gl_vouchers(company_id,voucher_date,description,source_type,source_id,payload_hash,created_by)
            values(tenant,opening_day,'Test opening balances','test_opening_balance','opening',
                encode(sha256(convert_to(normalized::text || opening_day::text,'UTF8')),'hex'),reviewer)
            returning id into new_voucher;
            for item in select value from jsonb_array_elements(normalized) loop
                line_number := line_number + 1;
                insert into public.gl_lines(company_id,voucher_id,line_no,account_id,debit,credit)
                values(tenant,new_voucher,line_number,(item->>'account_id')::uuid,
                    (item->>'debit')::numeric,(item->>'credit')::numeric);
            end loop;
            update public.gl_vouchers set posted=true where company_id=tenant and id=new_voucher;
            insert into public.test_opening_balances(company_id,voucher_id,opening_date,normalized_lines,reviewed_by)
                values(tenant,new_voucher,opening_day,normalized,reviewer);
            return query select new_voucher,false;
        end $$;
        revoke all on function public.test_post_opening_balance(uuid,uuid,date,jsonb,text) from public;
        grant execute on function public.test_post_opening_balance(uuid,uuid,date,jsonb,text) to tenali_runtime;
    """)


def downgrade():
    raise NotImplementedError("Test opening vouchers must not be discarded")
