"""Prevent new duplicate purchases without changing historical purchases."""
from alembic import op

revision = "090_purchase_duplicate_guard"
down_revision = "090_test_service_policy_approval"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        lock table public.purchases in share row exclusive mode;
        do $$ begin
            if not exists(
                select 1 from pg_class c join pg_roles u on u.rolname=current_user
                where c.oid='public.purchases'::regclass
                  and (c.relowner=u.oid or u.rolsuper)
                  and (not c.relforcerowsecurity or u.rolsuper or u.rolbypassrls)
            ) then
                raise exception 'Migration owner cannot safely inspect all purchases';
            end if;
        end $$;
        create index purchase_duplicate_lookup on public.purchases
            (company_id, vendor_party_id, purchase_date, total,
             lower(btrim(bill_number, chr(32)||chr(9)||chr(10)||chr(13)||chr(12)||chr(11))))
            where nullif(btrim(bill_number, chr(32)||chr(9)||chr(10)||chr(13)||chr(12)||chr(11)), '') is not null;

        create function public.purchase_duplicate_guard() returns trigger
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        begin
            if TG_OP='UPDATE' and
               (NEW.company_id, NEW.vendor_party_id, NEW.purchase_date, NEW.total, NEW.bill_number)
               is not distinct from
               (OLD.company_id, OLD.vendor_party_id, OLD.purchase_date, OLD.total, OLD.bill_number) then
                return NEW;
            end if;
            if current_setting('transaction_isolation') <> 'read committed' then
                raise exception 'Purchase duplicate protection requires read committed isolation'
                    using errcode='23514';
            end if;
            if nullif(btrim(NEW.bill_number, chr(32)||chr(9)||chr(10)||chr(13)||chr(12)||chr(11)), '') is null then
                raise exception 'Supplier invoice or reference number is required'
                    using errcode='23514';
            end if;
            perform pg_advisory_xact_lock(hashtextextended('purchase-duplicate:' || NEW.company_id::text,0));
            if exists (
                select 1 from public.purchases p
                where p.company_id=NEW.company_id and p.vendor_party_id=NEW.vendor_party_id
                  and p.purchase_date=NEW.purchase_date and p.total=NEW.total
                  and lower(btrim(p.bill_number, chr(32)||chr(9)||chr(10)||chr(13)||chr(12)||chr(11)))
                      =lower(btrim(NEW.bill_number, chr(32)||chr(9)||chr(10)||chr(13)||chr(12)||chr(11)))
                  and p.id is distinct from NEW.id
            ) then
                raise exception 'Duplicate purchase: vendor code, purchase date, amount and supplier invoice or reference number match'
                    using errcode='23505', constraint='purchase_duplicate_guard';
            end if;
            return NEW;
        end $$;
        create trigger purchase_duplicate_guard
            before insert or update of company_id, vendor_party_id, purchase_date, total, bill_number
            on public.purchases for each row execute function public.purchase_duplicate_guard();
    """)


def downgrade():
    op.execute("""
        drop trigger purchase_duplicate_guard on public.purchases;
        drop function public.purchase_duplicate_guard();
        drop index public.purchase_duplicate_lookup;
    """)
