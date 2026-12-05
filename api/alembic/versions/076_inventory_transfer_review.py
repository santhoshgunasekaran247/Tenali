"""Persist non-activating inventory opening reviews."""
from alembic import op

revision = "076_inventory_transfer_review"
down_revision = "075_purchase_gl_service"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        create table inventory_transfer_reviews (
            id uuid primary key default gen_random_uuid(),
            company_id uuid not null references companies(id),
            reviewed_by uuid not null references tenant_users(id),
            review_date date not null,
            inventory_account_id uuid not null,
            reviewed_value numeric not null
                check(reviewed_value >= 0 and reviewed_value <= 999999999999.99
                      and reviewed_value <> 'NaN'::numeric and trunc(reviewed_value,2)=reviewed_value),
            notes text not null check(length(trim(notes)) between 1 and 1000),
            state text not null default 'review_only' check(state='review_only'),
            evidence jsonb not null default '{}'::jsonb,
            created_at timestamptz not null default now(),
            unique(company_id,id),
            foreign key(company_id,inventory_account_id) references gl_accounts(company_id,id)
        );
        create index inventory_transfer_reviews_company on inventory_transfer_reviews(company_id,created_at,id);

        create function inventory_transfer_review_authorized(target_company uuid, target_user uuid)
        returns boolean language sql stable security definer set search_path=public,pg_temp as $$
            select target_company=tenali_current_company()
               and target_user=nullif(current_setting('app.actor_user_id',true),'')::uuid
               and exists(select 1 from tenant_memberships m join tenant_users u on u.id=m.user_id
                   where m.company_id=target_company and m.user_id=target_user
                     and m.is_active and u.is_active and m.role in ('owner','admin'))
        $$;
        revoke all on function inventory_transfer_review_authorized(uuid,uuid) from public;
        grant execute on function inventory_transfer_review_authorized(uuid,uuid) to tenali_runtime;

        create function inventory_transfer_review_guard() returns trigger language plpgsql as $$
        declare calculated_value numeric; ledger_value numeric; opening_ids jsonb; ledger_ids jsonb;
        begin
            if TG_OP <> 'INSERT' then
                raise exception 'Inventory transfer reviews are immutable';
            end if;
            if NEW.state <> 'review_only' then
                raise exception 'Inventory transfer activation is unavailable';
            end if;
            if NEW.review_date <> current_date then
                raise exception 'Review date must be the current database date';
            end if;
            if inventory_transfer_review_authorized(NEW.company_id,NEW.reviewed_by) is distinct from true then
                raise exception 'Inventory review requires the current tenant owner or administrator';
            end if;
            if current_setting('transaction_isolation') <> 'read committed' then
                raise exception 'Inventory review requires READ COMMITTED isolation';
            end if;
            perform pg_advisory_xact_lock(hashtextextended('gl-period:' || NEW.company_id::text,0));
            if not exists(select 1 from gl_accounts where company_id=NEW.company_id
                and id=NEW.inventory_account_id and account_type='asset' and is_active) then
                raise exception 'Select an active tenant inventory asset account';
            end if;
            if exists(
                with latest as (
                    select distinct on (store_id,product_id,variant_id)
                        id,company_id,store_id,product_id,variant_id,kind,effective_date,after_quantity
                    from inventory_valuation_events where company_id=NEW.company_id
                    order by store_id,product_id,variant_id,pool_sequence desc
                )
                select 1 from stock_balances b full join latest v
                  on b.company_id=v.company_id and b.store_id=v.store_id and b.product_id=v.product_id
                  and b.variant_id is not distinct from v.variant_id
                where coalesce(b.company_id,v.company_id)=NEW.company_id
                  and (v.id is null or v.kind <> 'OPENING' or v.effective_date>NEW.review_date
                       or coalesce(b.quantity,0)<>v.after_quantity)
            ) then
                raise exception 'Stock quantities require explicit matching opening events';
            end if;
            with latest as (
                select distinct on (store_id,product_id,variant_id) id,after_value
                from inventory_valuation_events where company_id=NEW.company_id
                order by store_id,product_id,variant_id,pool_sequence desc
            )
            select coalesce(sum(after_value),0),coalesce(jsonb_agg(id order by id),'[]'::jsonb)
                into calculated_value,opening_ids from latest;
            select coalesce(sum(l.debit-l.credit),0),coalesce(jsonb_agg(l.id order by l.id),'[]'::jsonb)
                into ledger_value,ledger_ids
                from gl_lines l join gl_vouchers v on v.company_id=l.company_id and v.id=l.voucher_id
                where l.company_id=NEW.company_id and l.account_id=NEW.inventory_account_id
                  and v.posted and v.voucher_date<=NEW.review_date;
            if exists(select 1 from gl_lines l join gl_vouchers v
                on v.company_id=l.company_id and v.id=l.voucher_id
                where l.company_id=NEW.company_id and l.account_id=NEW.inventory_account_id
                  and v.posted and v.voucher_date>NEW.review_date) then
                raise exception 'Future inventory ledger postings require separate review';
            end if;
            if NEW.reviewed_value <> calculated_value or NEW.reviewed_value <> ledger_value then
                raise exception 'Reviewed opening value must match valuation and inventory ledger';
            end if;
            NEW.evidence := jsonb_build_object('opening_event_ids',opening_ids,'ledger_line_ids',ledger_ids);
            NEW.created_at := clock_timestamp();
            return NEW;
        end $$;
        create trigger inventory_transfer_review_guard before insert or update or delete
            on inventory_transfer_reviews for each row execute function inventory_transfer_review_guard();
        alter table inventory_transfer_reviews enable row level security;
        create policy inventory_transfer_review_scope on inventory_transfer_reviews to tenali_runtime
            using (company_id=tenali_current_company()) with check (company_id=tenali_current_company());
        grant select,insert on inventory_transfer_reviews to tenali_runtime;
    """)


def downgrade():
    raise NotImplementedError("Inventory opening reviews must not be discarded by downgrade")
