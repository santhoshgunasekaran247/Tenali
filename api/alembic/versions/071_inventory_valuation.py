"""Add a transaction-owned valuation event store, without enabling stock integration."""
from alembic import op

revision = "071_inventory_valuation"
down_revision = "070_general_ledger"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        create table inventory_valuation_requests (
            id uuid primary key,
            company_id uuid not null references companies(id),
            source_type text not null check (length(trim(source_type)) between 1 and 80),
            source_id text not null check (length(trim(source_id)) between 1 and 200),
            source_line text not null check (length(trim(source_line)) between 1 and 200),
            operation text not null check (operation in ('OPENING','RECEIPT','ISSUE','TRANSFER','REVERSAL')),
            payload_hash text not null check (length(payload_hash)=64),
            event_count integer not null check (event_count in (1,2)),
            created_at timestamptz not null default now(),
            created_by uuid references tenant_users(id),
            unique(company_id,id),
            unique(company_id,source_type,source_id,source_line)
        );
        create table inventory_valuation_events (
            id uuid primary key,
            company_id uuid not null references companies(id),
            store_id uuid not null,
            product_id uuid not null,
            variant_id uuid references product_variants(id),
            effective_date date not null,
            kind text not null check (kind in ('OPENING','RECEIPT','ISSUE','REVERSAL')),
            request_id uuid not null,
            pool_sequence bigint not null check (pool_sequence > 0),
            previous_event_id uuid,
            quantity numeric(14,3) not null,
            value numeric(14,2) not null,
            before_quantity numeric(14,3) not null,
            before_value numeric(14,2) not null,
            after_quantity numeric(14,3) not null,
            after_value numeric(14,2) not null,
            reversal_of uuid,
            created_at timestamptz not null default now(),
            created_by uuid references tenant_users(id),
            unique(company_id,id),
            foreign key(company_id,request_id) references inventory_valuation_requests(company_id,id),
            foreign key(company_id,previous_event_id) references inventory_valuation_events(company_id,id),
            foreign key(company_id,store_id) references stores(company_id,id),
            foreign key(company_id,product_id) references products(company_id,id),
            foreign key(company_id,reversal_of) references inventory_valuation_events(company_id,id),
            check (quantity <> 'NaN'::numeric and value <> 'NaN'::numeric
               and before_quantity <> 'NaN'::numeric and before_value <> 'NaN'::numeric
               and after_quantity <> 'NaN'::numeric and after_value <> 'NaN'::numeric),
            check (quantity >= 0 and value >= 0 and before_quantity >= 0 and before_value >= 0
               and after_quantity >= 0 and after_value >= 0),
            check ((before_quantity <> 0 or before_value = 0)
               and (after_quantity <> 0 or after_value = 0)),
            check ((kind = 'REVERSAL') = (reversal_of is not null)),
            check (variant_id is null or variant_id <> '00000000-0000-0000-0000-000000000000'::uuid),
            check (reversal_of is null or reversal_of <> id),
            check (kind = 'OPENING' or quantity > 0),
            check (kind <> 'OPENING' or
                (before_quantity = 0 and before_value = 0 and after_quantity = quantity and after_value = value)),
            check (kind <> 'RECEIPT' or
                (after_quantity = before_quantity + quantity and after_value = before_value + value)),
            check (kind <> 'ISSUE' or
                (after_quantity = before_quantity - quantity and after_value = before_value - value))
        );
        create unique index inventory_valuation_sequence on inventory_valuation_events
            (company_id,store_id,product_id,coalesce(variant_id, '00000000-0000-0000-0000-000000000000'::uuid),
             pool_sequence);
        create unique index inventory_valuation_one_opening on inventory_valuation_events
            (company_id,store_id,product_id,coalesce(variant_id, '00000000-0000-0000-0000-000000000000'::uuid))
            where kind = 'OPENING';
        create unique index inventory_valuation_one_reversal on inventory_valuation_events(company_id,reversal_of)
            where reversal_of is not null;
        create index inventory_valuation_pool_date on inventory_valuation_events
            (company_id,store_id,product_id,variant_id,pool_sequence desc);

        create function inventory_valuation_guard() returns trigger language plpgsql as $$
        declare last_event inventory_valuation_events%rowtype;
                original inventory_valuation_events%rowtype;
                request_op text; requested_count integer; existing_count integer;
        begin
            if TG_OP <> 'INSERT' then
                raise exception 'Inventory valuation events are immutable';
            end if;
            if NEW.variant_id is not null and not exists(
                select 1 from product_variants
                where id=NEW.variant_id and product_id=NEW.product_id
            ) then
                raise exception 'Variant does not belong to product';
            end if;
            if not exists(select 1 from stores where company_id=NEW.company_id
                          and id=NEW.store_id and holds_stock) then
                raise exception 'Store must hold stock';
            end if;
            if current_setting('transaction_isolation') <> 'read committed' then
                raise exception 'Valuation writes require read committed isolation';
            end if;
            perform pg_advisory_xact_lock(hashtextextended('gl-period:' || NEW.company_id::text,0));
            perform pg_advisory_xact_lock(hashtextextended('inventory-pool:' || NEW.company_id::text || ':' ||
                NEW.product_id::text || ':' || coalesce(NEW.variant_id::text,'-') || ':' || NEW.store_id::text,0));
            if exists(select 1 from accounting_period_locks where company_id=NEW.company_id
                      and is_active and NEW.effective_date between period_start and period_end) then
                raise exception 'Accounting period is closed';
            end if;
            select operation,event_count into request_op,requested_count from inventory_valuation_requests
                where company_id=NEW.company_id and id=NEW.request_id;
            select count(*) into existing_count from inventory_valuation_events
                where company_id=NEW.company_id and request_id=NEW.request_id;
            if request_op is null or
                existing_count>=requested_count or
                (request_op='TRANSFER' and NEW.kind not in ('ISSUE','RECEIPT')) or
                (request_op<>'TRANSFER' and request_op<>NEW.kind) then
                raise exception 'Valuation event does not match request';
            end if;
            select * into last_event from inventory_valuation_events
                where company_id=NEW.company_id and store_id=NEW.store_id and product_id=NEW.product_id
                  and variant_id is not distinct from NEW.variant_id
                order by pool_sequence desc limit 1;
            if last_event.id is null then
                if NEW.kind <> 'OPENING' or NEW.pool_sequence <> 1 or NEW.previous_event_id is not null then
                    raise exception 'Explicit opening required';
                end if;
            else
                if NEW.kind='OPENING' or NEW.pool_sequence<>last_event.pool_sequence+1
                   or NEW.previous_event_id is distinct from last_event.id
                   or NEW.before_quantity<>last_event.after_quantity or NEW.before_value<>last_event.after_value
                   or NEW.effective_date<last_event.effective_date then
                    raise exception 'Valuation history must append to the latest event';
                end if;
            end if;
            if NEW.kind='ISSUE' and NEW.value <>
                (case when NEW.quantity=NEW.before_quantity then NEW.before_value
                      else round(NEW.before_value*NEW.quantity/nullif(NEW.before_quantity,0),2) end) then
                raise exception 'Issue must use moving weighted average';
            end if;
            if NEW.kind='REVERSAL' then
                select * into original from inventory_valuation_events
                    where company_id=NEW.company_id and id=NEW.reversal_of;
                if original.id is null or original.id is distinct from last_event.id
                   or original.kind not in ('ISSUE','RECEIPT')
                   or NEW.quantity<>original.quantity or NEW.value<>original.value
                   or NEW.after_quantity<>original.before_quantity or NEW.after_value<>original.before_value then
                    raise exception 'Only an exact latest-event reversal is allowed';
                end if;
            end if;
            return NEW;
        end $$;
        create trigger inventory_valuation_event_guard before insert or update or delete
            on inventory_valuation_events for each row execute function inventory_valuation_guard();
        create function inventory_valuation_request_guard() returns trigger language plpgsql as $$
        begin
            raise exception 'Inventory valuation requests are immutable';
        end $$;
        create trigger inventory_valuation_request_immutable before update or delete
            on inventory_valuation_requests for each row execute function inventory_valuation_request_guard();
        create function inventory_valuation_request_complete() returns trigger language plpgsql as $$
        declare n integer;
        begin
            select count(*) into n from inventory_valuation_events where company_id=NEW.company_id and request_id=NEW.id;
            if n<>NEW.event_count or
               (NEW.operation in ('OPENING','RECEIPT','ISSUE') and n<>1) or
               (NEW.operation='TRANSFER' and (n<>2 or not exists(
                   select 1 from inventory_valuation_events a join inventory_valuation_events b
                     on b.company_id=a.company_id and b.request_id=a.request_id
                   where a.company_id=NEW.company_id and a.request_id=NEW.id and a.kind='ISSUE'
                     and b.kind='RECEIPT' and a.product_id=b.product_id
                     and a.variant_id is not distinct from b.variant_id and a.store_id<>b.store_id
                     and a.quantity=b.quantity and a.value=b.value and a.effective_date=b.effective_date
               ))) or
               (NEW.operation='REVERSAL' and n=2 and not exists(
                   select 1 from inventory_valuation_events a
                   join inventory_valuation_events b on b.company_id=a.company_id and b.request_id=a.request_id and b.id<>a.id
                   join inventory_valuation_events oa on oa.company_id=a.company_id and oa.id=a.reversal_of
                   join inventory_valuation_events ob on ob.company_id=b.company_id and ob.id=b.reversal_of
                   join inventory_valuation_requests r on r.company_id=oa.company_id and r.id=oa.request_id
                   where a.company_id=NEW.company_id and a.request_id=NEW.id and oa.request_id=ob.request_id
                     and a.effective_date=b.effective_date and r.operation='TRANSFER'
               )) or
               (NEW.operation='REVERSAL' and n=1 and exists(
                   select 1 from inventory_valuation_events a
                   join inventory_valuation_events original on original.company_id=a.company_id and original.id=a.reversal_of
                   join inventory_valuation_requests r on r.company_id=original.company_id and r.id=original.request_id
                   where a.company_id=NEW.company_id and a.request_id=NEW.id and r.operation='TRANSFER'
               )) then
                raise exception 'Incomplete or invalid valuation request';
            end if;
            return null;
        end $$;
        create constraint trigger inventory_valuation_request_complete
            after insert on inventory_valuation_requests deferrable initially deferred
            for each row execute function inventory_valuation_request_complete();
        do $$ declare t text; begin
            foreach t in array array['inventory_valuation_requests','inventory_valuation_events'] loop
                execute format('alter table %I enable row level security',t);
                execute format('create policy inventory_valuation_company_scope on %I to tenali_runtime using (company_id=tenali_current_company()) with check (company_id=tenali_current_company())',t);
                execute format('grant select,insert on %I to tenali_runtime',t);
            end loop;
        end $$;
    """)


def downgrade():
    raise NotImplementedError("Inventory valuation records must not be discarded by downgrade")
