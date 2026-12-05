"""Add an independent general ledger; existing operational records are untouched."""
from alembic import op

revision = "070_general_ledger"
down_revision = "069_ai_upload_limit"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        create table gl_accounts (
            id uuid primary key default gen_random_uuid(),
            company_id uuid not null references companies(id),
            code text not null check(length(trim(code)) between 1 and 40),
            name text not null check(length(trim(name)) between 1 and 160),
            account_type text not null check(account_type in ('asset','liability','equity','income','expense')),
            is_active boolean not null default true,
            created_at timestamptz not null default now(),
            unique(company_id,id),
            unique(company_id,code)
        );
        create table gl_vouchers (
            id uuid primary key default gen_random_uuid(),
            company_id uuid not null references companies(id),
            voucher_date date not null,
            description text not null check(length(trim(description)) between 1 and 500),
            source_type text not null check(length(trim(source_type)) between 1 and 80),
            source_id text not null check(length(trim(source_id)) between 1 and 200),
            payload_hash text not null check(length(payload_hash)=64),
            reversal_of uuid,
            posted boolean not null default false,
            created_at timestamptz not null default now(),
            created_by uuid references tenant_users(id),
            unique(company_id,id),
            unique(company_id,source_type,source_id),
            unique(company_id,reversal_of),
            foreign key(company_id,reversal_of) references gl_vouchers(company_id,id),
            check(reversal_of is null or reversal_of <> id)
        );
        create table gl_lines (
            id uuid primary key default gen_random_uuid(),
            company_id uuid not null references companies(id),
            voucher_id uuid not null,
            line_no integer not null check(line_no > 0),
            account_id uuid not null,
            debit numeric(14,2) not null default 0,
            credit numeric(14,2) not null default 0,
            check(debit <> 'NaN'::numeric and credit <> 'NaN'::numeric),
            check((debit > 0 and credit = 0) or (credit > 0 and debit = 0)),
            unique(company_id,voucher_id,line_no),
            foreign key(company_id,voucher_id) references gl_vouchers(company_id,id),
            foreign key(company_id,account_id) references gl_accounts(company_id,id)
        );
        create index gl_vouchers_date on gl_vouchers(company_id,voucher_date) where posted;
        create index gl_lines_account on gl_lines(company_id,account_id,voucher_id);

        create function gl_runtime_period_lock() returns trigger language plpgsql as $$
        declare tenant uuid;
        begin
            if current_user <> 'tenali_runtime' then return null; end if;
            if current_setting('transaction_isolation') <> 'read committed' then
                raise exception 'Ledger writes require READ COMMITTED isolation';
            end if;
            tenant := tenali_current_company();
            if tenant is null then raise exception 'Tenant context required for ledger writes'; end if;
            perform pg_advisory_xact_lock(hashtextextended('gl-period:' || tenant::text,0));
            return null;
        end $$;
        create trigger gl_voucher_period_lock before insert or update or delete on gl_vouchers
            for each statement execute function gl_runtime_period_lock();
        create trigger gl_line_period_lock before insert or update or delete on gl_lines
            for each statement execute function gl_runtime_period_lock();
        create trigger gl_period_change_lock before insert or update or delete on accounting_period_locks
            for each statement execute function gl_runtime_period_lock();

        create function gl_guard_voucher() returns trigger language plpgsql as $$
        declare line_count integer; debits numeric; credits numeric;
        begin
            if TG_OP = 'DELETE' then
                raise exception 'General ledger vouchers cannot be deleted';
            end if;
            if TG_OP = 'INSERT' then
                if NEW.posted then raise exception 'Voucher must be created unposted'; end if;
                return NEW;
            end if;
            if OLD.posted then raise exception 'Posted vouchers are immutable'; end if;
            if NEW.company_id <> OLD.company_id or NEW.id <> OLD.id then
                raise exception 'Voucher identity cannot change';
            end if;
            if NEW.posted then
                if exists(select 1 from accounting_period_locks
                    where company_id=NEW.company_id and is_active
                    and NEW.voucher_date between period_start and period_end) then
                    raise exception 'Accounting period is closed';
                end if;
                select count(*),coalesce(sum(debit),0),coalesce(sum(credit),0)
                  into line_count,debits,credits from gl_lines
                  where company_id=NEW.company_id and voucher_id=NEW.id;
                if line_count < 2 or debits <= 0 or debits <> credits then
                    raise exception 'Voucher must have at least two balanced lines';
                end if;
                if exists(select 1 from gl_lines l join gl_accounts a
                    on a.company_id=l.company_id and a.id=l.account_id
                    where l.company_id=NEW.company_id and l.voucher_id=NEW.id and not a.is_active) then
                    raise exception 'Inactive account cannot be posted';
                end if;
                if NEW.reversal_of is not null then
                    if not exists(select 1 from gl_vouchers original
                        where original.company_id=NEW.company_id and original.id=NEW.reversal_of
                        and original.posted and original.reversal_of is null
                        and original.voucher_date <= NEW.voucher_date) then
                        raise exception 'Invalid reversal target or date';
                    end if;
                    if exists(
                        (select line_no,account_id,debit,credit from gl_lines
                         where company_id=NEW.company_id and voucher_id=NEW.id
                         except
                         select line_no,account_id,credit,debit from gl_lines
                         where company_id=NEW.company_id and voucher_id=NEW.reversal_of)
                        union all
                        (select line_no,account_id,credit,debit from gl_lines
                         where company_id=NEW.company_id and voucher_id=NEW.reversal_of
                         except
                         select line_no,account_id,debit,credit from gl_lines
                         where company_id=NEW.company_id and voucher_id=NEW.id)
                    ) then raise exception 'Reversal must exactly invert original lines'; end if;
                end if;
            end if;
            return NEW;
        end $$;
        create trigger gl_voucher_guard before insert or update or delete on gl_vouchers
            for each row execute function gl_guard_voucher();
        create function gl_guard_line() returns trigger language plpgsql as $$
        declare parent_posted boolean;
        begin
            if TG_OP <> 'INSERT' then
                raise exception 'General ledger lines cannot be changed or deleted';
            end if;
            select posted into parent_posted from gl_vouchers
                where company_id=NEW.company_id and id=NEW.voucher_id for update;
            if parent_posted is distinct from false then
                raise exception 'Lines require an unposted voucher';
            end if;
            return NEW;
        end $$;
        create trigger gl_line_guard before insert or update or delete on gl_lines
            for each row execute function gl_guard_line();
        create function gl_guard_account() returns trigger language plpgsql as $$
        begin
            if TG_OP='DELETE' then raise exception 'Ledger accounts cannot be deleted'; end if;
            if NEW.id <> OLD.id or NEW.company_id <> OLD.company_id
               or NEW.account_type <> OLD.account_type or NEW.code <> OLD.code then
                raise exception 'Ledger account identity and classification cannot change';
            end if;
            return NEW;
        end $$;
        create trigger gl_account_guard before update or delete on gl_accounts
            for each row execute function gl_guard_account();
        do $$ declare t text; begin
            foreach t in array array['gl_accounts','gl_vouchers','gl_lines'] loop
                execute format('alter table %I enable row level security',t);
                execute format('create policy gl_company_scope on %I to tenali_runtime using (company_id=tenali_current_company()) with check (company_id=tenali_current_company())',t);
                execute format('grant select,insert,update on %I to tenali_runtime',t);
            end loop;
        end $$;
    """)


def downgrade():
    raise NotImplementedError("General ledger records must not be discarded by downgrade")
