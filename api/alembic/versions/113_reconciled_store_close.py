"""Snapshot source-derived closes without reposting already-linked sales."""

from alembic import op

revision = "113_reconciled_store_close"
down_revision = "112_product_purchase_ledger"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        alter table public.store_daily_closes add column source_snapshot jsonb;
        do $$ declare constraint_name text; begin
            select conname into constraint_name from pg_constraint
                where conrelid='public.store_daily_closes'::regclass and contype='c'
                  and pg_get_constraintdef(oid) like '%reversal_voucher_id%';
            execute format('alter table public.store_daily_closes drop constraint %I',constraint_name);
        end $$;
        -- Run close checks after tenali_default_store assigns the source's store.
        drop trigger store_daily_close_invoice_guard on public.invoices;
        create trigger z_store_daily_close_invoice_guard before insert or update or delete on public.invoices
            for each row execute function public.store_daily_close_invoice_guard();
        alter table public.store_daily_closes add constraint store_close_reversal_state check(
            (status='closed' and reversed_at is null and reversed_by is null and reversal_voucher_id is null)
            or (status='reversed' and reversed_at is not null and reversed_by is not null
                and ((voucher_id is null and reversal_voucher_id is null) or reversal_voucher_id is not null)));

        create or replace function public.store_daily_close_invoice_guard() returns trigger
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        declare item jsonb; company uuid; store uuid; day date;
        begin
            if TG_OP='UPDATE' and
                (to_jsonb(NEW)-array['amount_received','collection_status','reminder_date','bad_debt_reason'])=
                (to_jsonb(OLD)-array['amount_received','collection_status','reminder_date','bad_debt_reason']) then
                return NEW;
            end if;
            for item in select data from (
                select case when TG_OP<>'INSERT' then to_jsonb(OLD) else null end data
                union all select case when TG_OP<>'DELETE' then to_jsonb(NEW) else null end
            ) candidates where data is not null loop
                company := (item->>'company_id')::uuid; store := (item->>'store_id')::uuid;
                day := (item->>'invoice_date')::date;
                perform pg_advisory_xact_lock(hashtextextended('gl-period:'||company::text,0));
                if exists(select 1 from public.store_daily_closes c where c.company_id=company
                    and c.store_id=store and c.business_date=day and c.status='closed') then
                    raise exception 'This store day is closed; reverse its close before changing sales' using errcode='23514';
                end if;
            end loop;
            if TG_OP='DELETE' then return OLD; end if;
            return NEW;
        end $$;

        create function public.store_close_tender_guard() returns trigger
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        declare item jsonb; company uuid; store uuid; day date;
        begin
            for item in select data from (
                select case when TG_OP<>'INSERT' then to_jsonb(OLD) else null end data
                union all select case when TG_OP<>'DELETE' then to_jsonb(NEW) else null end
            ) candidates where data is not null loop
                company := (item->>'company_id')::uuid;
                store := nullif(item->>'store_id','')::uuid;
                day := (item->>'transaction_date')::date;
                perform pg_advisory_xact_lock(hashtextextended('gl-period:'||company::text,0));
                if exists(select 1 from public.store_daily_closes c where c.company_id=company
                    and c.store_id=store and c.business_date=day and c.status='closed') then
                    raise exception 'This store day is closed; record the payment on an open day or reverse the close'
                        using errcode='23514';
                end if;
            end loop;
            if TG_OP='DELETE' then return OLD; end if;
            return NEW;
        end $$;
        create trigger z_store_close_tender_guard before insert or update or delete on public.account_transactions
            for each row execute function public.store_close_tender_guard();

        create or replace function public.store_daily_close_guard() returns trigger
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        begin
            if TG_OP='DELETE' then
                raise exception 'Store closes are immutable; reverse the close' using errcode='23514';
            end if;
            if public.ledger_accountant_authorized(NEW.company_id) is distinct from true then
                raise exception 'Current workspace accountant required' using errcode='42501';
            end if;
            perform pg_advisory_xact_lock(hashtextextended('gl-period:'||NEW.company_id::text,0));
            if TG_OP='INSERT' then
                if NEW.status<>'closed' or NEW.created_by is distinct from
                    nullif(current_setting('app.actor_user_id',true),'')::uuid
                   or NEW.voucher_id is not null or NEW.source_snapshot is null
                   or not exists(select 1 from public.stores where company_id=NEW.company_id
                       and id=NEW.store_id and is_active) then
                    raise exception 'Source snapshot, current actor and active store required' using errcode='23514';
                end if;
                return NEW;
            end if;
            if (to_jsonb(NEW)-array['voucher_id','status','reversal_voucher_id','reversed_by','reversed_at']) is distinct from
               (to_jsonb(OLD)-array['voucher_id','status','reversal_voucher_id','reversed_by','reversed_at']) then
                raise exception 'Store close evidence is immutable' using errcode='23514';
            end if;
            if OLD.status='closed' and NEW.status='closed' and OLD.voucher_id is null and NEW.voucher_id is not null
               and NEW.reversal_voucher_id is null and NEW.reversed_at is null and NEW.reversed_by is null
               and exists(select 1 from public.gl_vouchers where company_id=NEW.company_id
                   and id=NEW.voucher_id and posted and source_type='store_daily_close'
                   and source_id=NEW.id::text and voucher_date=NEW.business_date) then
                return NEW;
            end if;
            if OLD.status<>'closed' or NEW.status<>'reversed' or NEW.voucher_id is distinct from OLD.voucher_id
               or NEW.reversed_by is distinct from nullif(current_setting('app.actor_user_id',true),'')::uuid
               or NEW.reversed_at is null then
                raise exception 'Only an exact linked close reversal is permitted' using errcode='23514';
            end if;
            if OLD.voucher_id is not null and not exists(select 1 from public.gl_vouchers
                where company_id=NEW.company_id and id=NEW.reversal_voucher_id and posted
                  and reversal_of=OLD.voucher_id and source_type='store_daily_close_reversal'
                  and source_id=NEW.id::text) then
                raise exception 'Exact close reversal voucher required' using errcode='23514';
            end if;
            return NEW;
        end $$;
        create function public.store_close_complete() returns trigger
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        declare c public.store_daily_closes%rowtype;
        begin
            select * into c from public.store_daily_closes where company_id=NEW.company_id and id=NEW.id;
            if c.source_snapshot is not null and
               (c.source_snapshot->>'posting_required')::boolean and c.voucher_id is null then
                raise exception 'Source-derived close requires its consolidated voucher' using errcode='23514';
            end if;
            return null;
        end $$;
        create constraint trigger store_close_complete after insert or update on public.store_daily_closes
            deferrable initially deferred for each row execute function public.store_close_complete();
    """)


def downgrade():
    raise NotImplementedError("Source close evidence must be retained")
