"""Opt-in manual cash posting; activation is deliberately irreversible."""
from alembic import op

revision = "073_cash_gl_mapping"
down_revision = "072_purchase_gst_policy"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        alter table companies add column cash_gl_active boolean not null default false;
        alter table account_transactions add column cash_gl_voucher_id uuid;
        alter table account_transactions add constraint cash_gl_voucher_fk
            foreign key (company_id,cash_gl_voucher_id) references gl_vouchers(company_id,id);
        create unique index cash_gl_voucher_once
            on account_transactions(company_id,cash_gl_voucher_id)
            where cash_gl_voucher_id is not null;

        create table cash_gl_mappings (
            company_id uuid not null references companies(id),
            account_id uuid not null references accounts(id),
            ledger_account_id uuid not null,
            primary key(company_id,account_id),
            unique(company_id,ledger_account_id),
            foreign key(company_id,ledger_account_id) references gl_accounts(company_id,id)
        );
        alter table cash_gl_mappings enable row level security;
        create policy cash_gl_company_scope on cash_gl_mappings to tenali_runtime
            using (company_id=tenali_current_company()) with check (company_id=tenali_current_company());
        grant select,insert,update on cash_gl_mappings to tenali_runtime;

        create function cash_gl_guard_mapping() returns trigger language plpgsql as $$
        begin
            perform pg_advisory_xact_lock(hashtextextended('gl-period:' || new.company_id::text,0));
            if not exists(select 1 from accounts a where a.id=new.account_id and a.company_id=new.company_id
                          and a.is_active and a.party_id is null and a.account_type in ('cash','bank')
                          and a.opening_balance=0) or not exists(
                select 1 from gl_accounts g where g.id=new.ledger_account_id and g.company_id=new.company_id
                  and g.is_active and g.account_type='asset'
            ) then
                raise exception 'Cash mapping requires an active non-party zero-opening cash/bank account and active asset ledger' using errcode='23514';
            end if;
            if TG_OP='UPDATE' and new.ledger_account_id=old.ledger_account_id then return new; end if;
            if TG_OP='INSERT' and exists(
                select 1 from cash_gl_mappings where company_id=new.company_id
                  and account_id=new.account_id and ledger_account_id=new.ledger_account_id
            ) then return new; end if;
            if exists(select 1 from gl_lines l join gl_vouchers v
                      on v.company_id=l.company_id and v.id=l.voucher_id
                      where l.company_id=new.company_id and l.account_id=new.ledger_account_id and v.posted)
               or exists(select 1 from account_transactions t where t.company_id=new.company_id
                         and (t.from_account_id=new.account_id or t.to_account_id=new.account_id)) then
                raise exception 'Cash mapping cannot change after account or ledger activity' using errcode='23514';
            end if;
            return new;
        end $$;
        create trigger cash_gl_guard_mapping before insert or update on cash_gl_mappings
            for each row execute function cash_gl_guard_mapping();

        create function cash_gl_activation_guard() returns trigger language plpgsql as $$
        begin
            if old.cash_gl_active and not new.cash_gl_active then
                raise exception 'Cash ledger activation cannot be disabled' using errcode='23514';
            end if;
            if not old.cash_gl_active and new.cash_gl_active and exists(
                select 1 from account_transactions where company_id=new.id
            ) then
                raise exception 'Cash ledger activation requires a new tenant with no account transactions' using errcode='23514';
            end if;
            return new;
        end $$;
        create trigger cash_gl_activation_guard before update of cash_gl_active on companies
            for each row execute function cash_gl_activation_guard();

        create function cash_gl_source_guard() returns trigger language plpgsql as $$
        declare enabled boolean; original account_transactions%rowtype;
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
            -- Lock the company row so activation cannot race an unposted insert.
            -- The off path reads no cash-ledger table.
            select cash_gl_active into enabled from companies where id=new.company_id for share;
            if not coalesce(enabled,false) then return new; end if;
            if new.source_type is null and new.source_id is null and new.reversal_of_transaction_id is null then
                return new;
            end if;
            if new.source_type='reversal' and new.reversal_of_transaction_id is not null then
                select * into original from account_transactions
                    where company_id=new.company_id and id=new.reversal_of_transaction_id for share;
                if original.cash_gl_voucher_id is not null and original.source_type is null
                   and original.reversal_of_transaction_id is null
                   and new.source_id=original.id
                   and new.amount=original.amount
                   and new.from_account_id is not distinct from original.to_account_id
                   and new.to_account_id is not distinct from original.from_account_id
                   and new.transaction_date>=original.transaction_date then
                    return new;
                end if;
                raise exception 'Only linked manual transactions can be reversed while cash ledger is active' using errcode='23514';
            end if;
            raise exception 'This account transaction source is unsupported while cash ledger is active' using errcode='23514';
        end $$;
        create trigger cash_gl_source_guard before insert or update or delete on account_transactions
            for each row execute function cash_gl_source_guard();

        create function cash_gl_verify_source() returns trigger language plpgsql as $$
        declare enabled boolean; tx account_transactions%rowtype; voucher gl_vouchers%rowtype;
                old_voucher uuid; line_count integer;
        begin
            select cash_gl_active into enabled from companies where id=new.company_id;
            if not coalesce(enabled,false) then return null; end if;
            select * into tx from account_transactions where company_id=new.company_id and id=new.id;
            if not found or tx.cash_gl_voucher_id is null then
                raise exception 'An active cash ledger requires a linked voucher for every transaction' using errcode='23514';
            end if;
            select * into voucher from gl_vouchers
                where company_id=tx.company_id and id=tx.cash_gl_voucher_id;
            if not found or not voucher.posted or voucher.source_type<>'account_transaction'
               or voucher.source_id<>tx.id::text or voucher.voucher_date<>tx.transaction_date then
                raise exception 'Invalid cash transaction voucher link' using errcode='23514';
            end if;
            if tx.reversal_of_transaction_id is not null then
                select cash_gl_voucher_id into old_voucher from account_transactions
                    where company_id=tx.company_id and id=tx.reversal_of_transaction_id;
                if old_voucher is null or voucher.reversal_of is distinct from old_voucher then
                    raise exception 'Invalid cash voucher reversal link' using errcode='23514';
                end if;
            elsif voucher.reversal_of is not null then
                raise exception 'Manual transaction cannot link a reversal voucher' using errcode='23514';
            end if;
            select count(*) into line_count from gl_lines
                where company_id=tx.company_id and voucher_id=voucher.id;
            if line_count<>2 or not exists(
                select 1 from gl_lines d join gl_lines c on c.company_id=d.company_id
                    and c.voucher_id=d.voucher_id and c.account_id<>d.account_id
                where d.company_id=tx.company_id and d.voucher_id=voucher.id
                  and d.debit=tx.amount and d.credit=0 and c.credit=tx.amount and c.debit=0
            ) then
                raise exception 'Cash voucher must contain two distinct balanced transaction-amount lines' using errcode='23514';
            end if;
            if tx.reversal_of_transaction_id is null then
                if tx.from_account_id is null and tx.to_account_id is null then
                    raise exception 'Cash transaction needs an account' using errcode='23514';
                end if;
                if tx.from_account_id is not null and not exists(
                    select 1 from cash_gl_mappings m join accounts a on a.id=m.account_id and a.company_id=m.company_id
                    join gl_accounts g on g.id=m.ledger_account_id and g.company_id=m.company_id
                    join gl_lines l on l.company_id=m.company_id and l.voucher_id=voucher.id and l.account_id=g.id
                    where m.company_id=tx.company_id and m.account_id=tx.from_account_id
                      and a.is_active and a.party_id is null and a.account_type in ('cash','bank') and a.opening_balance=0
                      and g.is_active and g.account_type='asset' and l.credit=tx.amount
                ) then raise exception 'Source account needs an active cash or bank asset ledger mapping' using errcode='23514'; end if;
                if tx.to_account_id is not null and not exists(
                    select 1 from cash_gl_mappings m join accounts a on a.id=m.account_id and a.company_id=m.company_id
                    join gl_accounts g on g.id=m.ledger_account_id and g.company_id=m.company_id
                    join gl_lines l on l.company_id=m.company_id and l.voucher_id=voucher.id and l.account_id=g.id
                    where m.company_id=tx.company_id and m.account_id=tx.to_account_id
                      and a.is_active and a.party_id is null and a.account_type in ('cash','bank') and a.opening_balance=0
                      and g.is_active and g.account_type='asset' and l.debit=tx.amount
                ) then raise exception 'Destination account needs an active cash or bank asset ledger mapping' using errcode='23514'; end if;
                if (tx.from_account_id is null or tx.to_account_id is null) and exists(
                    select 1 from cash_gl_mappings m join gl_lines l
                      on l.company_id=m.company_id and l.account_id=m.ledger_account_id and l.voucher_id=voucher.id
                    where m.company_id=tx.company_id
                      and ((tx.from_account_id is null and l.credit=tx.amount)
                           or (tx.to_account_id is null and l.debit=tx.amount))
                ) then raise exception 'Use a transfer instead of a mapped cash ledger as counterpart' using errcode='23514'; end if;
            end if;
            return null;
        end $$;
        create constraint trigger cash_gl_verify_source after insert on account_transactions
            deferrable initially deferred for each row execute function cash_gl_verify_source();

        create function cash_gl_guard_voucher() returns trigger language plpgsql as $$
        declare enabled boolean;
        begin
            if not new.posted or old.posted then return new; end if;
            perform pg_advisory_xact_lock(hashtextextended('gl-period:' || new.company_id::text,0));
            select cash_gl_active into enabled from companies where id=new.company_id for share;
            if not coalesce(enabled,false) then return new; end if;
            if new.source_type<>'account_transaction' and exists(
                select 1 from gl_lines l join cash_gl_mappings m
                  on m.company_id=l.company_id and m.ledger_account_id=l.account_id
                where l.company_id=new.company_id and l.voucher_id=new.id
            ) then
                raise exception 'Mapped cash ledger accounts can only be posted through account transactions' using errcode='23514';
            end if;
            return new;
        end $$;
        create trigger cash_gl_guard_voucher before update of posted on gl_vouchers
            for each row execute function cash_gl_guard_voucher();

        create function cash_gl_verify_voucher() returns trigger language plpgsql as $$
        declare enabled boolean; v gl_vouchers%rowtype;
        begin
            select cash_gl_active into enabled from companies where id=new.company_id;
            if not coalesce(enabled,false) then return null; end if;
            select * into v from gl_vouchers where company_id=new.company_id and id=new.id;
            if v.posted and v.source_type='account_transaction' and not exists(
                select 1 from account_transactions t where t.company_id=v.company_id
                  and t.cash_gl_voucher_id=v.id and t.id::text=v.source_id
            ) then raise exception 'Cash voucher must be linked to its source transaction' using errcode='23514'; end if;
            return null;
        end $$;
        create constraint trigger cash_gl_verify_voucher after update of posted on gl_vouchers
            deferrable initially deferred for each row execute function cash_gl_verify_voucher();
    """)


def downgrade():
    raise NotImplementedError("Cash ledger links and activation must not be discarded")
