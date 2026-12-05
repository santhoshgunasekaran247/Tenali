"""Add a scoped accountant role and immutable store-day journal closes."""

from alembic import op

revision = "111_accountant_store_day_close"
down_revision = "110_single_login_reviewer_gate"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        alter table tenant_memberships drop constraint tenant_memberships_role_check;
        alter table tenant_memberships add constraint tenant_memberships_role_check
            check(role in ('owner','admin','accountant','staff','viewer'));

        create table store_daily_closes (
            id uuid primary key default gen_random_uuid(),
            company_id uuid not null references companies(id),
            store_id uuid not null,
            business_date date not null,
            attempt integer not null check(attempt > 0),
            payload_hash text not null check(length(payload_hash)=64),
            voucher_id uuid,
            reversal_voucher_id uuid,
            status text not null default 'closed' check(status in ('closed','reversed')),
            notes text not null default '' check(length(notes) <= 1000),
            created_by uuid not null references tenant_users(id),
            reversed_by uuid references tenant_users(id),
            created_at timestamptz not null default now(),
            reversed_at timestamptz,
            unique(company_id,id),
            unique(company_id,store_id,business_date,attempt),
            foreign key(company_id,store_id) references stores(company_id,id),
            foreign key(company_id,voucher_id) references gl_vouchers(company_id,id),
            foreign key(company_id,reversal_voucher_id) references gl_vouchers(company_id,id),
            check((status='closed' and reversed_at is null and reversed_by is null and reversal_voucher_id is null)
               or (status='reversed' and reversed_at is not null and reversed_by is not null
                   and reversal_voucher_id is not null))
        );
        create unique index store_daily_close_one_active
            on store_daily_closes(company_id,store_id,business_date) where status='closed';
        alter table store_daily_closes enable row level security;
        create policy store_daily_close_scope on store_daily_closes to tenali_runtime
            using(company_id=tenali_current_company()) with check(company_id=tenali_current_company());
        grant select,insert,update on store_daily_closes to tenali_runtime;

        create function store_daily_close_guard() returns trigger
            language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        begin
            if TG_OP='DELETE' then
                raise exception 'Store day closes are immutable; reverse the voucher instead' using errcode='23514';
            end if;
            if TG_OP='INSERT' then
                if NEW.status<>'closed' or NEW.created_by is distinct from
                    nullif(current_setting('app.actor_user_id',true),'')::uuid
                   or NEW.company_id is distinct from public.tenali_current_company()
                   or not exists(select 1 from public.stores s where s.company_id=NEW.company_id
                       and s.id=NEW.store_id and s.is_active) then
                    raise exception 'Store close requires the current actor, tenant and active store' using errcode='42501';
                end if;
                perform pg_advisory_xact_lock(hashtextextended('store-day-close:'||NEW.company_id::text||':'||
                    NEW.store_id::text||':'||NEW.business_date::text,0));
                return NEW;
            end if;
            if OLD.status='closed' and NEW.status='closed' and OLD.voucher_id is null
               and NEW.voucher_id is not null
               and NEW.company_id is not distinct from OLD.company_id
               and NEW.store_id is not distinct from OLD.store_id
               and NEW.business_date is not distinct from OLD.business_date
               and NEW.attempt is not distinct from OLD.attempt
               and NEW.payload_hash is not distinct from OLD.payload_hash
               and NEW.reversal_voucher_id is null
               and NEW.notes is not distinct from OLD.notes
               and NEW.created_by is not distinct from OLD.created_by
               and NEW.reversed_by is null and NEW.reversed_at is null
               and NEW.created_at is not distinct from OLD.created_at
               and exists(select 1 from public.gl_vouchers v where v.company_id=NEW.company_id
                   and v.id=NEW.voucher_id and v.posted and v.source_type='store_daily_close'
                   and v.source_id=NEW.id::text and v.voucher_date=NEW.business_date) then
                return NEW;
            end if;
            if OLD.status<>'closed' or NEW.status<>'reversed'
               or NEW.company_id is distinct from OLD.company_id or NEW.store_id is distinct from OLD.store_id
               or NEW.business_date is distinct from OLD.business_date or NEW.attempt is distinct from OLD.attempt
               or NEW.payload_hash is distinct from OLD.payload_hash or NEW.voucher_id is distinct from OLD.voucher_id
               or NEW.created_by is distinct from OLD.created_by or NEW.created_at is distinct from OLD.created_at
               or NEW.notes is distinct from OLD.notes
               or NEW.reversed_by is distinct from nullif(current_setting('app.actor_user_id',true),'')::uuid
               or NEW.reversed_at is null or NEW.reversal_voucher_id is null then
                raise exception 'Only a linked close reversal is permitted' using errcode='23514';
            end if;
            if not exists(select 1 from public.gl_vouchers v where v.company_id=NEW.company_id
                and v.id=NEW.reversal_voucher_id and v.posted and v.reversal_of=NEW.voucher_id
                and v.source_type='store_daily_close_reversal' and v.source_id=NEW.id::text) then
                raise exception 'Store close reversal voucher is not linked' using errcode='23514';
            end if;
            return NEW;
        end $$;
        create trigger store_daily_close_guard before insert or update or delete on store_daily_closes
            for each row execute function store_daily_close_guard();

        create function store_daily_close_invoice_guard() returns trigger
            language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        declare company uuid; store uuid; day date;
        begin
            if TG_OP='DELETE' then
                company:=OLD.company_id; store:=OLD.store_id; day:=OLD.invoice_date;
            else
                company:=NEW.company_id; store:=NEW.store_id; day:=NEW.invoice_date;
            end if;
            if exists(select 1 from public.store_daily_closes c where c.company_id=company
                and c.store_id=store and c.business_date=day and c.status='closed') then
                raise exception 'This store day is closed; reverse its close before changing sales' using errcode='23514';
            end if;
            if TG_OP='UPDATE' and exists(select 1 from public.store_daily_closes c where c.company_id=OLD.company_id
                and c.store_id=OLD.store_id and c.business_date=OLD.invoice_date and c.status='closed') then
                raise exception 'This store day is closed; reverse its close before changing sales' using errcode='23514';
            end if;
            if TG_OP='DELETE' then return OLD; end if;
            return NEW;
        end $$;
        create trigger store_daily_close_invoice_guard before insert or update or delete on invoices
            for each row execute function store_daily_close_invoice_guard();
    """)


def downgrade():
    op.execute("""
        drop trigger if exists store_daily_close_invoice_guard on invoices;
        drop function if exists store_daily_close_invoice_guard();
        drop trigger if exists store_daily_close_guard on store_daily_closes;
        drop function if exists store_daily_close_guard();
        drop table if exists store_daily_closes;
        alter table tenant_memberships drop constraint tenant_memberships_role_check;
        alter table tenant_memberships add constraint tenant_memberships_role_check
            check(role in ('owner','admin','staff','viewer'));
    """)
