"""Fence opt-in borrowing GL postings behind irreversible test-tenant activation."""
from alembic import op

revision = "078_borrowing_gl_posting"
down_revision = "077_borrowing_gl_review"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        alter table companies add column borrowing_gl_active boolean not null default false;
        alter table borrowings add column borrowing_gl_key text;
        alter table borrowings add column borrowing_gl_hash text;
        create unique index borrowing_gl_request_unique on borrowings(company_id,borrowing_gl_key)
            where borrowing_gl_key is not null;

        -- Only a database administrator can explicitly designate disposable test tenants.
        create table borrowing_gl_test_allowlist (
            company_id uuid primary key references companies(id),
            reason text not null check(length(trim(reason)) between 1 and 500)
        );
        revoke all on borrowing_gl_test_allowlist from public,tenali_runtime;
        create table borrowing_gl_mappings (
            company_id uuid not null references companies(id),
            party_id uuid not null references parties(id),
            side text not null check(side in ('asset','liability')),
            ledger_account_id uuid not null,
            review_id uuid not null unique references borrowing_gl_reviews(id),
            approved_by uuid not null references tenant_users(id),
            created_at timestamptz not null default now(),
            primary key(company_id,party_id,side),
            unique(company_id,ledger_account_id),
            foreign key(company_id,ledger_account_id) references gl_accounts(company_id,id)
        );
        create table borrowing_gl_activation (
            company_id uuid primary key references companies(id),
            approved_by uuid not null references tenant_users(id),
            activated_at timestamptz not null default now()
        );
        create table borrowing_gl_balances (
            company_id uuid not null,
            party_id uuid not null,
            side text not null,
            balance numeric(14,2) not null default 0 check(balance>=0),
            last_date date,
            primary key(company_id,party_id,side),
            foreign key(company_id,party_id,side) references borrowing_gl_mappings(company_id,party_id,side)
        );
        revoke all on borrowing_gl_balances from public,tenali_runtime;
        alter table borrowing_gl_mappings enable row level security;
        create policy borrowing_gl_mapping_scope on borrowing_gl_mappings to tenali_runtime
            using(company_id=tenali_current_company()) with check(company_id=tenali_current_company());
        grant select,insert on borrowing_gl_mappings to tenali_runtime;
        alter table borrowing_gl_activation enable row level security;
        create policy borrowing_gl_activation_scope on borrowing_gl_activation to tenali_runtime
            using(company_id=tenali_current_company()) with check(company_id=tenali_current_company());
        grant select,insert on borrowing_gl_activation to tenali_runtime;

        create function borrowing_gl_mapping_guard() returns trigger language plpgsql
            security definer set search_path=pg_catalog,public,pg_temp as $$
        declare r public.borrowing_gl_reviews%rowtype;
        begin
            if TG_OP <> 'INSERT' then raise exception 'Borrowing GL mappings are immutable' using errcode='23514'; end if;
            if public.borrowing_gl_review_authorized(NEW.company_id,NEW.approved_by) is distinct from true then
                raise exception 'Borrowing GL mapping requires the current tenant owner or administrator' using errcode='23514';
            end if;
            perform pg_advisory_xact_lock(hashtextextended('gl-period:' || NEW.company_id::text,0));
            perform 1 from public.companies where id=NEW.company_id for update;
            if exists(select 1 from public.companies where id=NEW.company_id and borrowing_gl_active) then
                raise exception 'Borrowing GL mappings are frozen after activation' using errcode='23514';
            end if;
            select * into r from public.borrowing_gl_reviews where id=NEW.review_id and company_id=NEW.company_id;
            if not found or r.party_id<>NEW.party_id or r.side<>NEW.side
               or r.ledger_account_id<>NEW.ledger_account_id or r.state<>'review_only'
               or not exists(select 1 from public.parties p where p.id=NEW.party_id and p.company_id=NEW.company_id and p.is_active)
               or not exists(select 1 from public.gl_accounts a where a.id=NEW.ledger_account_id
                   and a.company_id=NEW.company_id and a.is_active and a.account_type=NEW.side)
               or exists(select 1 from public.cash_gl_mappings m where m.company_id=NEW.company_id
                   and m.ledger_account_id=NEW.ledger_account_id)
               or exists(select 1 from public.borrowings b where b.company_id=NEW.company_id and b.party_id=NEW.party_id)
               or exists(select 1 from public.gl_lines l join public.gl_vouchers v
                   on v.company_id=l.company_id and v.id=l.voucher_id
                   where l.company_id=NEW.company_id and l.account_id=NEW.ledger_account_id and v.posted) then
                raise exception 'Borrowing mapping requires an explicit current review and unused tenant party ledger' using errcode='23514';
            end if;
            NEW.created_at := clock_timestamp();
            return NEW;
        end $$;
        create trigger borrowing_gl_mapping_guard before insert or update or delete on borrowing_gl_mappings
            for each row execute function borrowing_gl_mapping_guard();
        create function borrowing_gl_mapping_balance() returns trigger language plpgsql
            security definer set search_path=pg_catalog,public,pg_temp as $$
        begin
            insert into public.borrowing_gl_balances(company_id,party_id,side)
                values(NEW.company_id,NEW.party_id,NEW.side);
            return null;
        end $$;
        create trigger borrowing_gl_mapping_balance after insert on borrowing_gl_mappings
            for each row execute function borrowing_gl_mapping_balance();

        create function borrowing_gl_activation_guard() returns trigger language plpgsql
            security definer set search_path=pg_catalog,public,pg_temp as $$
        begin
            if TG_OP <> 'INSERT' then raise exception 'Borrowing GL activation is irreversible' using errcode='23514'; end if;
            if current_setting('transaction_isolation')<>'read committed' then
                raise exception 'Borrowing GL requires read committed isolation' using errcode='23514';
            end if;
            if public.borrowing_gl_review_authorized(NEW.company_id,NEW.approved_by) is distinct from true then
                raise exception 'Borrowing GL activation requires the current tenant owner or administrator' using errcode='23514';
            end if;
            perform pg_advisory_xact_lock(hashtextextended('gl-period:' || NEW.company_id::text,0));
            perform 1 from public.companies where id=NEW.company_id for update;
            perform 1 from public.borrowing_gl_test_allowlist where company_id=NEW.company_id for share;
            if not found then
                raise exception 'Borrowing GL tenant is not database-allowlisted for testing' using errcode='23514';
            end if;
            if not exists(select 1 from public.companies where id=NEW.company_id and cash_gl_active and not borrowing_gl_active)
               or not exists(select 1 from public.cash_gl_mappings where company_id=NEW.company_id)
               or not exists(select 1 from public.borrowing_gl_mappings where company_id=NEW.company_id)
               or exists(select 1 from public.borrowings where company_id=NEW.company_id)
               or exists(select 1 from public.deleted_records
                         where company_id=NEW.company_id and entity_type='borrowings')
               or exists(select 1 from public.accounts where company_id=NEW.company_id and opening_balance<>0)
               or exists(select 1 from public.borrowing_gl_mappings m
                    left join public.parties p on p.company_id=m.company_id and p.id=m.party_id
                    left join public.gl_accounts g on g.company_id=m.company_id and g.id=m.ledger_account_id
                    where m.company_id=NEW.company_id and (p.id is null or not p.is_active
                        or g.id is null or not g.is_active or g.account_type<>m.side
                        or exists(select 1 from public.cash_gl_mappings c where c.company_id=m.company_id
                                  and c.ledger_account_id=m.ledger_account_id)
                        or exists(select 1 from public.gl_lines l join public.gl_vouchers v
                            on v.company_id=l.company_id and v.id=l.voucher_id
                            where l.company_id=m.company_id and l.account_id=m.ledger_account_id and v.posted)))
               or exists(select 1 from public.cash_gl_mappings m
                    left join public.accounts a on a.company_id=m.company_id and a.id=m.account_id
                    left join public.gl_accounts g on g.company_id=m.company_id and g.id=m.ledger_account_id
                    where m.company_id=NEW.company_id and (a.id is null or not a.is_active or a.party_id is not null
                        or a.account_type not in ('cash','bank') or a.opening_balance<>0
                        or g.id is null or not g.is_active or g.account_type<>'asset')) then
                raise exception 'Borrowing GL activation requires new history and valid explicit cash and party mappings' using errcode='23514';
            end if;
            NEW.activated_at := clock_timestamp();
            return NEW;
        end $$;
        create trigger borrowing_gl_activation_guard before insert or update or delete on borrowing_gl_activation
            for each row execute function borrowing_gl_activation_guard();
        create function borrowing_gl_activate_company() returns trigger language plpgsql
            security definer set search_path=pg_catalog,public,pg_temp as $$
        begin
            update public.companies set borrowing_gl_active=true where id=NEW.company_id;
            return null;
        end $$;
        create trigger borrowing_gl_activate_company after insert on borrowing_gl_activation
            for each row execute function borrowing_gl_activate_company();
        create function borrowing_gl_company_guard() returns trigger language plpgsql
            security definer set search_path=pg_catalog,public,pg_temp as $$
        begin
            if TG_OP='INSERT' then
                if NEW.borrowing_gl_active then raise exception 'Borrowing GL requires reviewed activation' using errcode='23514'; end if;
                return NEW;
            end if;
            if OLD.borrowing_gl_active and not NEW.borrowing_gl_active then
                raise exception 'Borrowing GL activation cannot be disabled' using errcode='23514';
            end if;
            if not OLD.borrowing_gl_active and NEW.borrowing_gl_active
               and not exists(select 1 from public.borrowing_gl_activation where company_id=NEW.id) then
                raise exception 'Borrowing GL requires reviewed activation' using errcode='23514';
            end if;
            return NEW;
        end $$;
        create trigger borrowing_gl_company_guard before insert or update of borrowing_gl_active on companies
            for each row execute function borrowing_gl_company_guard();

        create function borrowing_gl_period_guard() returns trigger language plpgsql as $$
        declare c uuid;
        begin
            if TG_OP='UPDATE' and NEW.company_id is distinct from OLD.company_id then
                raise exception 'Accounting period tenant cannot change' using errcode='23514';
            end if;
            c := case when TG_OP='DELETE' then OLD.company_id else NEW.company_id end;
            perform pg_advisory_xact_lock(hashtextextended('gl-period:' || c::text,0));
            if TG_OP='DELETE' then return OLD; end if;
            return NEW;
        end $$;
        create trigger borrowing_gl_period_guard before insert or update or delete on accounting_period_locks
            for each row execute function borrowing_gl_period_guard();

        create function borrowing_gl_borrowing_guard() returns trigger language plpgsql
            security definer set search_path=pg_catalog,public,pg_temp as $$
        declare enabled boolean; ledger_side text; delta numeric; changed integer;
        begin
            if TG_OP='DELETE' then
                if OLD.borrowing_gl_key is not null then
                    raise exception 'Posted borrowing entries cannot be deleted' using errcode='23514';
                end if;
                return OLD;
            end if;
            if TG_OP='UPDATE' and OLD.borrowing_gl_key is not null
               and NEW.company_id is distinct from OLD.company_id then
                raise exception 'Posted borrowing entries cannot change tenant' using errcode='23514';
            end if;
            select borrowing_gl_active into enabled from public.companies where id=NEW.company_id for share;
            if not coalesce(enabled,false) then
                if NEW.borrowing_gl_key is not null or NEW.borrowing_gl_hash is not null then
                    raise exception 'Borrowing GL is not active' using errcode='23514';
                end if;
                return NEW;
            end if;
            if NEW.company_id is distinct from public.tenali_current_company() then
                raise exception 'Borrowing GL tenant scope required' using errcode='23514';
            end if;
            perform 1 from public.borrowing_gl_test_allowlist where company_id=NEW.company_id for share;
            if not found then
                raise exception 'Borrowing GL tenant is not database-allowlisted for testing' using errcode='23514';
            end if;
            if TG_OP='UPDATE' then
                if OLD.source_transaction_id is null and NEW.source_transaction_id is not null
                   and (to_jsonb(NEW)-'source_transaction_id')=(to_jsonb(OLD)-'source_transaction_id') then
                    return NEW;
                end if;
                raise exception 'Posted borrowing entries cannot be modified' using errcode='23514';
            end if;
            if current_setting('transaction_isolation')<>'read committed' then
                raise exception 'Borrowing GL requires read committed isolation' using errcode='23514';
            end if;
            perform pg_advisory_xact_lock(hashtextextended('gl-period:' || NEW.company_id::text,0));
            if NEW.borrowing_gl_key is null or length(trim(NEW.borrowing_gl_key)) not between 1 and 200
               or NEW.borrowing_gl_key<>trim(NEW.borrowing_gl_key)
               or NEW.borrowing_gl_hash is null or NEW.borrowing_gl_hash !~ '^[0-9a-f]{64}$'
               or NEW.account_id is null or NEW.source_transaction_id is not null then
                raise exception 'Borrowing GL requires an explicit account and idempotent submission' using errcode='23514';
            end if;
            ledger_side := case when NEW.direction in ('borrow','repay') then 'liability'
                                when NEW.direction in ('lend','collect') then 'asset' end;
            if ledger_side is null or NEW.amount<=0 or not exists(
                select 1 from public.borrowing_gl_mappings m join public.gl_accounts g
                  on g.company_id=m.company_id and g.id=m.ledger_account_id
                join public.parties p on p.company_id=m.company_id and p.id=m.party_id
                where m.company_id=NEW.company_id and m.party_id=NEW.party_id and m.side=ledger_side
                  and g.is_active and g.account_type=ledger_side and p.is_active
            ) or not exists(
                select 1 from public.cash_gl_mappings m join public.accounts a
                  on a.company_id=m.company_id and a.id=m.account_id
                join public.gl_accounts g on g.company_id=m.company_id and g.id=m.ledger_account_id
                where m.company_id=NEW.company_id and m.account_id=NEW.account_id
                  and a.is_active and a.party_id is null and a.account_type in ('cash','bank') and a.opening_balance=0
                  and g.is_active and g.account_type='asset'
            ) then raise exception 'Borrowing GL needs active explicit party and cash mappings' using errcode='23514'; end if;
            delta := case when NEW.direction in ('borrow','lend') then NEW.amount else -NEW.amount end;
            update public.borrowing_gl_balances set balance=balance+delta,last_date=NEW.transaction_date
                where company_id=NEW.company_id and party_id=NEW.party_id and side=ledger_side
                  and (last_date is null or last_date<=NEW.transaction_date) and balance+delta>=0;
            get diagnostics changed = row_count;
            if changed<>1 then
                raise exception 'Borrowing GL cap exceeded or transaction date is earlier than the latest entry' using errcode='23514';
            end if;
            return NEW;
        end $$;
        create trigger borrowing_gl_borrowing_guard before insert or update or delete on borrowings
            for each row execute function borrowing_gl_borrowing_guard();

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
            if new.source_type='reversal' and new.reversal_of_transaction_id is not null then
                select * into original from account_transactions
                    where company_id=new.company_id and id=new.reversal_of_transaction_id for share;
                if original.cash_gl_voucher_id is not null
                   and (original.source_type is null or (coalesce(borrowing_enabled,false)
                       and original.source_type='borrowing' and exists(
                           select 1 from borrowings b where b.company_id=original.company_id
                             and b.id=original.source_id and b.source_transaction_id=original.id
                       )))
                   and original.reversal_of_transaction_id is null and new.source_id=original.id
                   and new.amount=original.amount
                   and new.from_account_id is not distinct from original.to_account_id
                   and new.to_account_id is not distinct from original.from_account_id
                   and new.transaction_date>=original.transaction_date then return new; end if;
                raise exception 'Only linked manual or supported borrowing transactions can be reversed while cash ledger is active' using errcode='23514';
            end if;
            raise exception 'This account transaction source is unsupported while cash ledger is active' using errcode='23514';
        end $$;

        create function borrowing_gl_reversal_guard() returns trigger language plpgsql
            security definer set search_path=pg_catalog,public,pg_temp as $$
        declare enabled boolean; b public.borrowings%rowtype; ledger_side text; delta numeric; changed integer;
        begin
            if NEW.reversal_of_transaction_id is null then return NEW; end if;
            select borrowing_gl_active into enabled from public.companies where id=NEW.company_id for share;
            if not coalesce(enabled,false) then return NEW; end if;
            select b0.* into b from public.account_transactions t join public.borrowings b0
                on b0.company_id=t.company_id and b0.id=t.source_id and b0.source_transaction_id=t.id
                where t.company_id=NEW.company_id and t.id=NEW.reversal_of_transaction_id
                  and t.source_type='borrowing' and t.cash_gl_voucher_id is not null;
            if not found then return NEW; end if;
            if NEW.company_id is distinct from public.tenali_current_company()
               or current_setting('transaction_isolation')<>'read committed' then
                raise exception 'Borrowing reversal requires tenant scope and read committed isolation' using errcode='23514';
            end if;
            perform 1 from public.borrowing_gl_test_allowlist where company_id=NEW.company_id for share;
            if not found then
                raise exception 'Borrowing GL tenant is not database-allowlisted for testing' using errcode='23514';
            end if;
            perform pg_advisory_xact_lock(hashtextextended('gl-period:' || NEW.company_id::text,0));
            ledger_side := case when b.direction in ('borrow','repay') then 'liability' else 'asset' end;
            delta := case when b.direction in ('borrow','lend') then -b.amount else b.amount end;
            update public.borrowing_gl_balances set balance=balance+delta,last_date=NEW.transaction_date
                where company_id=b.company_id and party_id=b.party_id and side=ledger_side
                  and (last_date is null or last_date<=NEW.transaction_date) and balance+delta>=0;
            get diagnostics changed = row_count;
            if changed<>1 then
                raise exception 'Reverse settlements first; reversal date cannot precede the latest entry' using errcode='23514';
            end if;
            return NEW;
        end $$;
        create trigger borrowing_gl_reversal_guard before insert on account_transactions
            for each row execute function borrowing_gl_reversal_guard();

        create function borrowing_gl_verify_borrowing() returns trigger language plpgsql
            security definer set search_path=pg_catalog,public,pg_temp as $$
        declare enabled boolean; b public.borrowings%rowtype; t public.account_transactions%rowtype;
                v public.gl_vouchers%rowtype; party_ledger uuid; cash_ledger uuid;
        begin
            select borrowing_gl_active into enabled from public.companies where id=NEW.company_id;
            if not coalesce(enabled,false) then return null; end if;
            select * into b from public.borrowings where company_id=NEW.company_id and id=NEW.id;
            if not found then raise exception 'Borrowing source cannot disappear' using errcode='23514'; end if;
            select * into t from public.account_transactions where company_id=b.company_id and id=b.source_transaction_id;
            select * into v from public.gl_vouchers where company_id=b.company_id and id=t.cash_gl_voucher_id;
            select ledger_account_id into party_ledger from public.borrowing_gl_mappings
                where company_id=b.company_id and party_id=b.party_id
                  and side=case when b.direction in ('borrow','repay') then 'liability' else 'asset' end;
            select ledger_account_id into cash_ledger from public.cash_gl_mappings
                where company_id=b.company_id and account_id=b.account_id;
            if b.borrowing_gl_key is null or t.id is null or t.source_type is distinct from 'borrowing'
               or t.source_id is distinct from b.id or t.amount is distinct from b.amount
               or t.transaction_date is distinct from b.transaction_date or t.store_id is distinct from b.store_id
               or t.reversal_of_transaction_id is not null or party_ledger is null or cash_ledger is null
               or v.id is null or not v.posted or v.source_type is distinct from 'account_transaction'
               or v.source_id is distinct from t.id::text or v.voucher_date is distinct from b.transaction_date
               or v.reversal_of is not null or
                  (select count(*) from public.gl_lines where company_id=b.company_id and voucher_id=v.id)<>2
               or not exists(select 1 from public.gl_lines l where l.company_id=b.company_id and l.voucher_id=v.id
                  and l.account_id=party_ledger
                  and ((b.direction in ('borrow','collect') and l.credit=b.amount and l.debit=0)
                    or (b.direction in ('repay','lend') and l.debit=b.amount and l.credit=0)))
               or not exists(select 1 from public.gl_lines l where l.company_id=b.company_id and l.voucher_id=v.id
                  and l.account_id=cash_ledger
                  and ((b.direction in ('borrow','collect') and l.debit=b.amount and l.credit=0)
                    or (b.direction in ('repay','lend') and l.credit=b.amount and l.debit=0)))
               or not exists(select 1 from public.posting_requests r where r.company_id=b.company_id
                   and r.operation='borrowing_gl' and r.request_key=b.borrowing_gl_key
                   and r.payload_hash=b.borrowing_gl_hash and r.response->>'id'=b.id::text) then
                raise exception 'Borrowing GL requires its exact linked cash transaction and balanced voucher' using errcode='23514';
            end if;
            return null;
        end $$;
        create constraint trigger borrowing_gl_verify_borrowing after insert or update on borrowings
            deferrable initially deferred for each row execute function borrowing_gl_verify_borrowing();

        create function borrowing_gl_verify_cash() returns trigger language plpgsql
            security definer set search_path=pg_catalog,public,pg_temp as $$
        declare enabled boolean; t public.account_transactions%rowtype; original public.account_transactions%rowtype;
                v public.gl_vouchers%rowtype;
        begin
            select borrowing_gl_active into enabled from public.companies where id=NEW.company_id;
            if not coalesce(enabled,false) then return null; end if;
            select * into t from public.account_transactions where company_id=NEW.company_id and id=NEW.id;
            if t.source_type='borrowing' and not exists(select 1 from public.borrowings b
                where b.company_id=t.company_id and b.id=t.source_id and b.source_transaction_id=t.id
                  and b.borrowing_gl_key is not null) then
                raise exception 'Borrowing cash transaction needs its exact borrowing source' using errcode='23514';
            end if;
            if t.reversal_of_transaction_id is not null then
                select * into original from public.account_transactions
                    where company_id=t.company_id and id=t.reversal_of_transaction_id;
                if original.source_type='borrowing' then
                    select * into v from public.gl_vouchers where company_id=t.company_id and id=t.cash_gl_voucher_id;
                    if not exists(select 1 from public.borrowings b where b.company_id=original.company_id
                        and b.id=original.source_id and b.source_transaction_id=original.id
                        and b.borrowing_gl_key is not null)
                       or v.id is null or not v.posted or v.reversal_of is distinct from original.cash_gl_voucher_id then
                        raise exception 'Borrowing reversal requires its exact linked voucher reversal' using errcode='23514';
                    end if;
                end if;
            end if;
            return null;
        end $$;
        create constraint trigger borrowing_gl_verify_cash after insert on account_transactions
            deferrable initially deferred for each row execute function borrowing_gl_verify_cash();

        create function borrowing_gl_request_guard() returns trigger language plpgsql
            security definer set search_path=pg_catalog,public,pg_temp as $$
        declare b public.borrowings%rowtype; party_name text;
        begin
            if TG_OP <> 'INSERT' and OLD.operation='borrowing_gl' then
                raise exception 'Borrowing GL submission history is immutable' using errcode='23514';
            end if;
            if TG_OP='DELETE' then return OLD; end if;
            if NEW.operation<>'borrowing_gl' then return NEW; end if;
            if TG_OP<>'INSERT' or NEW.company_id is distinct from public.tenali_current_company()
               or not exists(select 1 from public.companies where id=NEW.company_id and borrowing_gl_active) then
                raise exception 'Invalid borrowing GL submission history' using errcode='23514';
            end if;
            select * into b from public.borrowings where company_id=NEW.company_id
                and borrowing_gl_key=NEW.request_key and borrowing_gl_hash=NEW.payload_hash;
            select legal_name into party_name from public.parties where company_id=b.company_id and id=b.party_id;
            if b.id is null or not exists(select 1 from public.account_transactions t join public.gl_vouchers v
                on v.company_id=t.company_id and v.id=t.cash_gl_voucher_id
                where t.company_id=b.company_id and t.id=b.source_transaction_id and v.posted)
               or NEW.response->>'id' is distinct from b.id::text
               or NEW.response->>'company_id' is distinct from b.company_id::text
               or NEW.response->>'party_id' is distinct from b.party_id::text
               or NEW.response->>'party_name' is distinct from party_name
               or NEW.response->>'direction' is distinct from b.direction
               or (NEW.response->>'amount')::numeric is distinct from b.amount
               or (NEW.response->>'transaction_date')::date is distinct from b.transaction_date
               or NEW.response->>'account_id' is distinct from b.account_id::text
               or NEW.response->>'reference' is distinct from b.reference
               or NEW.response->>'notes' is distinct from b.notes
               or (NEW.response->>'created_at')::timestamptz is distinct from b.created_at then
                raise exception 'Borrowing GL submission response must match its linked source' using errcode='23514';
            end if;
            NEW.created_at := clock_timestamp();
            return NEW;
        end $$;
        create trigger borrowing_gl_request_guard before insert or update or delete on posting_requests
            for each row execute function borrowing_gl_request_guard();

        create function borrowing_gl_voucher_guard() returns trigger language plpgsql
            security definer set search_path=pg_catalog,public,pg_temp as $$
        declare enabled boolean;
        begin
            if not NEW.posted or OLD.posted then return NEW; end if;
            perform pg_advisory_xact_lock(hashtextextended('gl-period:' || NEW.company_id::text,0));
            select borrowing_gl_active into enabled from public.companies where id=NEW.company_id for share;
            if not coalesce(enabled,false) then return NEW; end if;
            if exists(select 1 from public.gl_lines l join public.borrowing_gl_mappings m
                    on m.company_id=l.company_id and m.ledger_account_id=l.account_id
                    where l.company_id=NEW.company_id and l.voucher_id=NEW.id)
               and not (NEW.source_type='account_transaction' and exists(
                    select 1 from public.account_transactions t where t.company_id=NEW.company_id
                      and t.id::text=NEW.source_id and
                        (t.source_type='borrowing' or (t.source_type='reversal' and exists(
                            select 1 from public.account_transactions o where o.company_id=t.company_id
                              and o.id=t.reversal_of_transaction_id and o.source_type='borrowing')))
               )) then
                raise exception 'Borrowing party ledgers can only be used by linked borrowing transactions' using errcode='23514';
            end if;
            return NEW;
        end $$;
        create trigger borrowing_gl_voucher_guard before update of posted on gl_vouchers
            for each row execute function borrowing_gl_voucher_guard();

        create function borrowing_gl_freeze_cash_mapping() returns trigger language plpgsql
            security definer set search_path=pg_catalog,public,pg_temp as $$
        declare c uuid; enabled boolean;
        begin
            if TG_OP='UPDATE' and NEW.company_id is distinct from OLD.company_id then
                raise exception 'Cash mapping tenant cannot change' using errcode='23514';
            end if;
            c := case when TG_OP='DELETE' then OLD.company_id else NEW.company_id end;
            perform pg_advisory_xact_lock(hashtextextended('gl-period:' || c::text,0));
            select borrowing_gl_active into enabled from public.companies where id=c for share;
            if coalesce(enabled,false) then
                raise exception 'Cash mappings are frozen while borrowing GL is active' using errcode='23514';
            end if;
            if TG_OP='DELETE' then return OLD; end if;
            return NEW;
        end $$;
        create trigger borrowing_gl_freeze_cash_mapping before insert or update or delete on cash_gl_mappings
            for each row execute function borrowing_gl_freeze_cash_mapping();
        create function borrowing_gl_freeze_account() returns trigger language plpgsql
            security definer set search_path=pg_catalog,public,pg_temp as $$
        declare enabled boolean;
        begin
            select borrowing_gl_active into enabled from public.companies where id=OLD.company_id for share;
            if coalesce(enabled,false)
               and exists(select 1 from public.cash_gl_mappings where company_id=OLD.company_id and account_id=OLD.id)
               and (TG_OP='DELETE' or NEW.is_active is distinct from OLD.is_active
                    or NEW.account_type is distinct from OLD.account_type
                    or NEW.party_id is distinct from OLD.party_id
                    or NEW.opening_balance is distinct from OLD.opening_balance
                    or NEW.company_id is distinct from OLD.company_id) then
                raise exception 'Mapped cash account classification is frozen while borrowing GL is active' using errcode='23514';
            end if;
            if TG_OP='DELETE' then return OLD; end if;
            return NEW;
        end $$;
        create trigger borrowing_gl_freeze_account before update or delete on accounts
            for each row execute function borrowing_gl_freeze_account();
        create function borrowing_gl_freeze_ledger() returns trigger language plpgsql
            security definer set search_path=pg_catalog,public,pg_temp as $$
        declare enabled boolean;
        begin
            select borrowing_gl_active into enabled from public.companies where id=OLD.company_id for share;
            if NEW.is_active is distinct from OLD.is_active
               and coalesce(enabled,false)
               and (exists(select 1 from public.borrowing_gl_mappings where company_id=OLD.company_id and ledger_account_id=OLD.id)
                    or exists(select 1 from public.cash_gl_mappings where company_id=OLD.company_id and ledger_account_id=OLD.id)) then
                raise exception 'Mapped ledger accounts are frozen while borrowing GL is active' using errcode='23514';
            end if;
            return NEW;
        end $$;
        create trigger borrowing_gl_freeze_ledger before update on gl_accounts
            for each row execute function borrowing_gl_freeze_ledger();
        create function borrowing_gl_freeze_party() returns trigger language plpgsql
            security definer set search_path=pg_catalog,public,pg_temp as $$
        declare enabled boolean;
        begin
            select borrowing_gl_active into enabled from public.companies where id=OLD.company_id for share;
            if coalesce(enabled,false)
               and exists(select 1 from public.borrowing_gl_mappings where company_id=OLD.company_id and party_id=OLD.id)
               and (TG_OP='DELETE' or NEW.is_active is distinct from OLD.is_active
                    or NEW.company_id is distinct from OLD.company_id) then
                raise exception 'Mapped parties are frozen while borrowing GL is active' using errcode='23514';
            end if;
            if TG_OP='DELETE' then return OLD; end if;
            return NEW;
        end $$;
        create trigger borrowing_gl_freeze_party before update or delete on parties
            for each row execute function borrowing_gl_freeze_party();
    """)


def downgrade():
    raise NotImplementedError("Borrowing GL activation and links must not be discarded")
