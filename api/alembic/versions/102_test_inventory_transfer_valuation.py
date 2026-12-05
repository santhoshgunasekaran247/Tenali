"""Allow only reviewed, fully linked test inventory transfers."""
from alembic import op

revision = "102_test_inventory_transfer"
down_revision = "101_test_gst_refund_review"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        create table public.test_inventory_transfer_authorizations (
            company_id uuid not null,
            transfer_id uuid not null references public.stock_transfers(id),
            transaction_id bigint not null,
            created_at timestamptz not null default clock_timestamp(),
            primary key(company_id,transfer_id,transaction_id)
        );
        revoke all on public.test_inventory_transfer_authorizations from public,tenali_runtime;
        create table public.test_inventory_transfer_balance_evidence (
            company_id uuid not null,
            transfer_id uuid not null,
            transaction_id bigint not null,
            store_id uuid not null,
            product_id uuid not null,
            variant_key uuid not null,
            primary key(company_id,transfer_id,transaction_id,store_id,product_id,variant_key)
        );
        revoke all on public.test_inventory_transfer_balance_evidence from public,tenali_runtime;

        create function public.test_inventory_is_fenced(tenant uuid) returns boolean
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        begin
            if tenant is null or tenant is distinct from public.tenali_current_company() then
                raise exception 'Tenant context required for inventory transfer' using errcode='42501';
            end if;
            return exists(select 1 from public.test_inventory_writer_fences where company_id=tenant);
        end $$;
        revoke all on function public.test_inventory_is_fenced(uuid) from public;
        grant execute on function public.test_inventory_is_fenced(uuid) to tenali_runtime;

        create function public.test_inventory_transfer_authorized(tenant uuid) returns boolean
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        declare authorized_transfer uuid;
        begin
            authorized_transfer := nullif(current_setting('app.test_inventory_transfer_id',true),'')::uuid;
            if tenant is null or authorized_transfer is null then return false; end if;
            return exists(select 1 from public.test_inventory_transfer_authorizations a
                where a.company_id=tenant and a.transfer_id=authorized_transfer
                  and a.transaction_id=txid_current());
        end $$;
        revoke all on function public.test_inventory_transfer_authorized(uuid) from public,tenali_runtime;

        create function public.test_inventory_authorize_transfer(tenant uuid, transfer uuid) returns void
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        begin
            if (session_user='tenali_runtime' or current_user='tenali_runtime'
                or current_setting('role',true)='tenali_runtime') is not true
               or tenant is null or tenant is distinct from public.tenali_current_company() then
                raise exception 'Tenant-scoped inventory transfer required' using errcode='42501';
            end if;
            if current_setting('transaction_isolation') <> 'read committed' then
                raise exception 'Inventory transfer requires READ COMMITTED isolation' using errcode='23514';
            end if;
            if transfer is null or not exists(select 1 from public.test_inventory_writer_fences
                where company_id=tenant) or not exists(select 1 from public.stock_transfers
                where company_id=tenant and id=transfer) then
                raise exception 'Reviewed test inventory transfer required' using errcode='23514';
            end if;
            perform pg_advisory_xact_lock(hashtextextended('gl-period:' || tenant::text,0));
            insert into public.test_inventory_transfer_authorizations(company_id,transfer_id,transaction_id)
                values(tenant,transfer,txid_current()) on conflict do nothing;
            perform set_config('app.test_inventory_transfer_id',transfer::text,true);
        end $$;
        revoke all on function public.test_inventory_authorize_transfer(uuid,uuid) from public;
        grant execute on function public.test_inventory_authorize_transfer(uuid,uuid) to tenali_runtime;

        create or replace function public.test_inventory_writer_statement() returns trigger
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        declare tenant uuid; account uuid;
        begin
            if (session_user='tenali_runtime' or current_user='tenali_runtime'
                or current_setting('role',true)='tenali_runtime') is not true then
                return null;
            end if;
            if current_setting('transaction_isolation') <> 'read committed' then
                raise exception 'Inventory fence requires READ COMMITTED isolation' using errcode='23514';
            end if;
            tenant := public.tenali_current_company();
            if tenant is null then raise exception 'Tenant context required for inventory fence' using errcode='42501'; end if;
            perform pg_advisory_xact_lock(hashtextextended('gl-period:' || tenant::text,0));
            account := public.test_inventory_fenced_account(tenant);
            if account is not null and TG_TABLE_NAME in
                ('stock_balances','stock_movements','inventory_valuation_requests','inventory_valuation_events')
               and not public.test_inventory_transfer_authorized(tenant) then
                raise exception 'Test inventory writes require a valuation-linked transfer'
                    using errcode='23514';
            end if;
            return null;
        end $$;

        create function public.test_inventory_transfer_row_guard() returns trigger
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        declare tenant uuid; transfer_id uuid; transfer_row public.stock_transfers%rowtype;
                expected_delta numeric; line jsonb;
        begin
            tenant := public.tenali_current_company();
            if tenant is null or public.test_inventory_fenced_account(tenant) is null then
                if TG_OP='DELETE' then return OLD; end if;
                return NEW;
            end if;
            transfer_id := nullif(current_setting('app.test_inventory_transfer_id',true),'')::uuid;
            if not public.test_inventory_transfer_authorized(tenant) then
                raise exception 'Reviewed test inventory transfer authorization required' using errcode='23514';
            end if;
            select * into transfer_row from public.stock_transfers
                where company_id=tenant and id=transfer_id;
            if not found then raise exception 'Authorized stock transfer not found' using errcode='23514'; end if;

            if TG_TABLE_NAME='stock_movements' then
                if TG_OP<>'INSERT' or NEW.company_id<>tenant or NEW.reference_type<>'stock_transfer'
                   or NEW.reference_id is distinct from transfer_id
                   or not exists(select 1 from jsonb_array_elements(transfer_row.lines) l
                       where (l->>'product_id')::uuid=NEW.product_id
                         and nullif(l->>'variant_id','')::uuid is not distinct from NEW.variant_id
                         and (l->>'quantity')::numeric=NEW.quantity
                         and ((NEW.store_id=transfer_row.from_store_id and NEW.movement_type='TRANSFER_OUT')
                           or (NEW.store_id=transfer_row.to_store_id and NEW.movement_type='TRANSFER_IN'))) then
                    raise exception 'Stock movement does not match the authorized transfer' using errcode='23514';
                end if;
            elsif TG_TABLE_NAME='stock_balances' then
                if TG_OP='DELETE' then
                    raise exception 'Authorized transfers cannot delete stock balances' using errcode='23514';
                end if;
                if NEW.company_id<>tenant or (TG_OP='UPDATE' and
                   (NEW.store_id is distinct from OLD.store_id or NEW.product_id is distinct from OLD.product_id
                    or NEW.variant_id is distinct from OLD.variant_id
                    or (to_jsonb(NEW)-'quantity') is distinct from (to_jsonb(OLD)-'quantity'))) then
                    raise exception 'Stock balance identity can only change by a transfer quantity' using errcode='23514';
                end if;
                expected_delta := null;
                for line in select value from jsonb_array_elements(transfer_row.lines) loop
                    if (line->>'product_id')::uuid=NEW.product_id
                       and nullif(line->>'variant_id','')::uuid is not distinct from NEW.variant_id then
                        if NEW.store_id=transfer_row.from_store_id then
                            expected_delta := -(line->>'quantity')::numeric;
                        elsif NEW.store_id=transfer_row.to_store_id then
                            expected_delta := (line->>'quantity')::numeric;
                        end if;
                    end if;
                end loop;
                if expected_delta is null or
                   (TG_OP='INSERT' and (expected_delta<=0 or NEW.quantity<>expected_delta)) or
                   (TG_OP='UPDATE' and NEW.quantity-OLD.quantity<>expected_delta) then
                    raise exception 'Stock balance change does not match the authorized transfer' using errcode='23514';
                end if;
                insert into public.test_inventory_transfer_balance_evidence
                    (company_id,transfer_id,transaction_id,store_id,product_id,variant_key)
                values(tenant,transfer_id,txid_current(),NEW.store_id,NEW.product_id,
                       coalesce(NEW.variant_id,'00000000-0000-0000-0000-000000000000'::uuid))
                on conflict do nothing;
                if not found then
                    raise exception 'Transfer may change each stock pool only once' using errcode='23514';
                end if;
            elsif TG_TABLE_NAME='inventory_valuation_requests' then
                if TG_OP<>'INSERT' or NEW.company_id<>tenant
                   or NEW.source_id<>transfer_id::text
                   or (transfer_row.reversal_of_transfer_id is null and NEW.source_type<>'stock_transfer')
                   or (transfer_row.reversal_of_transfer_id is not null
                       and NEW.source_type<>'stock_transfer_reversal')
                   or (transfer_row.reversal_of_transfer_id is null and NEW.operation<>'TRANSFER')
                   or (transfer_row.reversal_of_transfer_id is not null and NEW.operation<>'REVERSAL')
                   or not exists(select 1 from jsonb_array_elements(transfer_row.lines) l
                       where NEW.source_line=(l->>'product_id') || ':' ||
                           coalesce(nullif(l->>'variant_id',''),'-')) then
                    raise exception 'Valuation request does not match the authorized transfer' using errcode='23514';
                end if;
            elsif TG_TABLE_NAME='inventory_valuation_events' then
                if TG_OP<>'INSERT' or NEW.company_id<>tenant
                   or (transfer_row.reversal_of_transfer_id is null and
                       ((NEW.store_id=transfer_row.from_store_id and NEW.kind<>'ISSUE')
                        or (NEW.store_id=transfer_row.to_store_id and NEW.kind<>'RECEIPT')
                        or NEW.store_id not in (transfer_row.from_store_id,transfer_row.to_store_id)))
                   or (transfer_row.reversal_of_transfer_id is not null and NEW.kind<>'REVERSAL')
                   or not exists(select 1 from public.inventory_valuation_requests r
                       join jsonb_array_elements(transfer_row.lines) l on true
                       where r.company_id=tenant and r.id=NEW.request_id
                         and r.source_id=transfer_id::text
                         and r.source_type=case when transfer_row.reversal_of_transfer_id is null
                                                 then 'stock_transfer' else 'stock_transfer_reversal' end
                         and r.source_line=(l->>'product_id') || ':' ||
                             coalesce(nullif(l->>'variant_id',''),'-')
                         and (l->>'product_id')::uuid=NEW.product_id
                         and nullif(l->>'variant_id','')::uuid is not distinct from NEW.variant_id
                         and (l->>'quantity')::numeric=NEW.quantity
                         and NEW.store_id in (transfer_row.from_store_id,transfer_row.to_store_id))
                   or (transfer_row.reversal_of_transfer_id is not null and
                       not exists(select 1 from public.inventory_valuation_events original
                           join public.inventory_valuation_requests original_request
                             on original_request.company_id=original.company_id
                            and original_request.id=original.request_id
                           where original.company_id=tenant and original.id=NEW.reversal_of
                             and original_request.source_type='stock_transfer'
                             and original_request.source_id=transfer_row.reversal_of_transfer_id::text
                             and original.product_id=NEW.product_id
                             and original.variant_id is not distinct from NEW.variant_id
                             and original.store_id=NEW.store_id
                             and original.quantity=NEW.quantity and original.value=NEW.value)) then
                    raise exception 'Valuation event does not match the authorized transfer' using errcode='23514';
                end if;
            end if;
            if TG_OP='DELETE' then return OLD; end if;
            return NEW;
        end $$;

        do $$ declare name text; begin
            foreach name in array array['stock_balances','stock_movements',
                'inventory_valuation_requests','inventory_valuation_events'] loop
                execute format('create trigger test_inventory_transfer_row_guard before insert or update or delete on public.%I for each row execute function public.test_inventory_transfer_row_guard()',name);
            end loop;
        end $$;

        create function public.test_inventory_transfer_complete() returns trigger
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        declare t public.stock_transfers%rowtype; original public.stock_transfers%rowtype;
                line jsonb; expected_source_line text; request_events integer;
                stock_quantity numeric; valuation_quantity numeric; pool_store uuid;
        begin
            select * into t from public.stock_transfers
                where company_id=NEW.company_id and id=NEW.transfer_id;
            if not found then raise exception 'Authorized stock transfer not found' using errcode='23514'; end if;
            if t.reversal_of_transfer_id is not null then
                select * into original from public.stock_transfers
                    where company_id=t.company_id and id=t.reversal_of_transfer_id;
                if not found or t.from_store_id<>original.to_store_id or t.to_store_id<>original.from_store_id
                   or t.lines is distinct from original.lines then
                    raise exception 'Transfer reversal must exactly swap the original transfer' using errcode='23514';
                end if;
            end if;
            if (select count(*) from public.stock_movements
                where company_id=t.company_id and reference_type='stock_transfer'
                  and reference_id=t.id) <> jsonb_array_length(t.lines)*2 then
                raise exception 'Transfer movements are incomplete' using errcode='23514';
            end if;
            if (select count(*) from public.test_inventory_transfer_balance_evidence
                where company_id=t.company_id and transfer_id=t.id
                  and transaction_id=NEW.transaction_id) <> jsonb_array_length(t.lines)*2 then
                raise exception 'Transfer stock balance evidence is incomplete' using errcode='23514';
            end if;
            for line in select value from jsonb_array_elements(t.lines) loop
                expected_source_line := (line->>'product_id') || ':' || coalesce(nullif(line->>'variant_id',''),'-');
                if (select count(*) from public.stock_movements m
                    where m.company_id=t.company_id and m.reference_type='stock_transfer'
                      and m.reference_id=t.id and m.product_id=(line->>'product_id')::uuid
                      and m.variant_id is not distinct from nullif(line->>'variant_id','')::uuid
                      and m.quantity=(line->>'quantity')::numeric
                      and ((m.store_id=t.from_store_id and m.movement_type='TRANSFER_OUT')
                        or (m.store_id=t.to_store_id and m.movement_type='TRANSFER_IN'))) <> 2 then
                    raise exception 'Transfer movements do not match transfer lines' using errcode='23514';
                end if;
                select r.event_count into request_events from public.inventory_valuation_requests r
                    where r.company_id=t.company_id
                      and r.source_type=case when t.reversal_of_transfer_id is null
                                            then 'stock_transfer' else 'stock_transfer_reversal' end
                      and r.source_id=t.id::text and r.source_line=expected_source_line
                      and r.operation=case when t.reversal_of_transfer_id is null
                                          then 'TRANSFER' else 'REVERSAL' end;
                if not found or request_events<>2 then
                    raise exception 'Transfer valuation evidence is incomplete' using errcode='23514';
                end if;
                if (select count(*) from public.inventory_valuation_events e
                    join public.inventory_valuation_requests r
                      on r.company_id=e.company_id and r.id=e.request_id
                    where r.company_id=t.company_id
                      and r.source_type=case when t.reversal_of_transfer_id is null
                                            then 'stock_transfer' else 'stock_transfer_reversal' end
                      and r.source_id=t.id::text and r.source_line=expected_source_line
                      and e.product_id=(line->>'product_id')::uuid
                      and e.variant_id is not distinct from nullif(line->>'variant_id','')::uuid
                      and e.quantity=(line->>'quantity')::numeric
                      and e.effective_date=t.transfer_date
                      and e.store_id in (t.from_store_id,t.to_store_id)
                      and e.kind=case when t.reversal_of_transfer_id is null
                                      then case when e.store_id=t.from_store_id
                                                then 'ISSUE' else 'RECEIPT' end
                                      else 'REVERSAL' end) <> 2 then
                    raise exception 'Transfer valuation events do not match transfer lines' using errcode='23514';
                end if;
                if t.reversal_of_transfer_id is not null and
                   (select count(*) from public.inventory_valuation_events e
                     join public.inventory_valuation_requests r
                       on r.company_id=e.company_id and r.id=e.request_id
                     join public.inventory_valuation_events original_event
                       on original_event.company_id=e.company_id and original_event.id=e.reversal_of
                     join public.inventory_valuation_requests oldr
                       on oldr.company_id=original_event.company_id and oldr.id=original_event.request_id
                    where r.company_id=t.company_id
                      and r.source_type='stock_transfer_reversal' and r.source_id=t.id::text
                      and r.source_line=expected_source_line
                      and oldr.source_type='stock_transfer'
                      and oldr.source_id=t.reversal_of_transfer_id::text
                      and oldr.source_line=expected_source_line
                      and original_event.product_id=e.product_id
                      and original_event.variant_id is not distinct from e.variant_id
                      and original_event.store_id=e.store_id
                      and original_event.quantity=e.quantity and original_event.value=e.value) <> 2 then
                    raise exception 'Transfer reversal valuation does not link to the original' using errcode='23514';
                end if;
                for pool_store in select unnest(array[t.from_store_id,t.to_store_id]) loop
                    select coalesce(b.quantity,0) into stock_quantity
                        from (select 1) seed left join public.stock_balances b
                          on b.company_id=t.company_id and b.store_id=pool_store
                         and b.product_id=(line->>'product_id')::uuid
                         and b.variant_id is not distinct from nullif(line->>'variant_id','')::uuid;
                    select e.after_quantity into valuation_quantity
                        from public.inventory_valuation_events e
                        join public.inventory_valuation_requests r
                          on r.company_id=e.company_id and r.id=e.request_id
                        where r.company_id=t.company_id
                          and r.source_type=case when t.reversal_of_transfer_id is null
                                                then 'stock_transfer' else 'stock_transfer_reversal' end
                          and r.source_id=t.id::text and r.source_line=expected_source_line
                          and e.store_id=pool_store and e.effective_date=t.transfer_date;
                    if stock_quantity is distinct from valuation_quantity then
                        raise exception 'Stock and valuation do not reconcile after transfer' using errcode='23514';
                    end if;
                end loop;
            end loop;
            if (select count(*) from public.inventory_valuation_requests
                where company_id=t.company_id
                  and source_type=case when t.reversal_of_transfer_id is null
                                      then 'stock_transfer' else 'stock_transfer_reversal' end
                  and source_id=t.id::text) <> jsonb_array_length(t.lines) then
                raise exception 'Transfer valuation request count does not match its lines' using errcode='23514';
            end if;
            delete from public.test_inventory_transfer_balance_evidence
                where company_id=NEW.company_id and transfer_id=NEW.transfer_id
                  and transaction_id=NEW.transaction_id;
            return null;
        end $$;
        create constraint trigger test_inventory_transfer_complete
            after insert on public.test_inventory_transfer_authorizations
            deferrable initially deferred for each row
            execute function public.test_inventory_transfer_complete();

        create function public.test_inventory_transfer_document_guard() returns trigger
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        declare tenant uuid;
        begin
            if (session_user='tenali_runtime' or current_user='tenali_runtime'
                or current_setting('role',true)='tenali_runtime') is not true then
                return null;
            end if;
            tenant := public.tenali_current_company();
            if tenant is null or NEW.company_id is distinct from tenant then
                raise exception 'Inventory transfer tenant context mismatch' using errcode='42501';
            end if;
            if public.test_inventory_fenced_account(tenant) is not null and not exists(
                select 1 from public.test_inventory_transfer_authorizations a
                where a.company_id=tenant and a.transfer_id=NEW.id
                  and a.transaction_id=txid_current()) then
                raise exception 'Fenced transfers require transaction-scoped valuation authorization'
                    using errcode='23514';
            end if;
            return null;
        end $$;
        create constraint trigger test_inventory_transfer_document_guard
            after insert on public.stock_transfers
            deferrable initially deferred for each row
            execute function public.test_inventory_transfer_document_guard();
    """)


def downgrade():
    raise NotImplementedError("Inventory transfer evidence cannot be removed by downgrade")
