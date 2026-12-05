"""Protect the test inventory fence across nested security-definer calls."""
from alembic import op

revision = "103_inventory_definer_fence"
down_revision = "102_test_inventory_transfer"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        create function public.test_inventory_restricted_session() returns boolean
        language sql stable set search_path=pg_catalog,public,pg_temp as $$
            select session_user='tenali_runtime'
                or current_setting('role',true)='tenali_runtime'
                or not exists (
                    select 1 from pg_roles r
                    where r.rolname=session_user
                      and (r.rolsuper or r.rolbypassrls or r.oid=(
                          select relowner from pg_class
                          where oid='public.test_inventory_writer_fences'::regclass
                      ))
                )
        $$;
        revoke all on function public.test_inventory_restricted_session() from public,tenali_runtime;

        create or replace function public.test_inventory_writer_statement() returns trigger
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        declare tenant uuid; account uuid;
        begin
            if not public.test_inventory_restricted_session() then return null; end if;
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
                raise exception 'Test inventory is quarantined: writes require a valuation-linked transfer'
                    using errcode='23514';
            end if;
            return null;
        end $$;

        create or replace function public.test_inventory_tenant_row() returns trigger
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        declare tenant uuid;
        begin
            if not public.test_inventory_restricted_session() then
                if TG_OP='DELETE' then return OLD; end if;
                return NEW;
            end if;
            tenant := public.tenali_current_company();
            if tenant is null
               or (TG_OP<>'INSERT' and OLD.company_id is distinct from tenant)
               or (TG_OP<>'DELETE' and NEW.company_id is distinct from tenant) then
                raise exception 'Inventory writer tenant context mismatch' using errcode='42501';
            end if;
            if TG_OP='DELETE' then return OLD; end if;
            return NEW;
        end $$;

        create or replace function public.test_inventory_ledger_row() returns trigger
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        declare tenant uuid; account uuid; item jsonb; voucher uuid;
        begin
            if not public.test_inventory_restricted_session() then
                if TG_OP='DELETE' then return OLD; end if;
                return NEW;
            end if;
            tenant := public.tenali_current_company();
            account := public.test_inventory_fenced_account(tenant);
            if account is null then
                if TG_OP='DELETE' then return OLD; end if;
                return NEW;
            end if;
            if TG_TABLE_NAME='gl_accounts' then
                if TG_OP<>'INSERT' and OLD.company_id=tenant and OLD.id=account then
                    raise exception 'Quarantined inventory account cannot be changed' using errcode='23514';
                end if;
            elsif TG_TABLE_NAME='gl_lines' then
                item := case when TG_OP='DELETE' then to_jsonb(OLD) else to_jsonb(NEW) end;
                if ((item->>'company_id')::uuid=tenant and (item->>'account_id')::uuid=account)
                   or (TG_OP='UPDATE' and OLD.company_id=tenant and OLD.account_id=account) then
                    raise exception 'Quarantined inventory account cannot receive ledger lines' using errcode='23514';
                end if;
            elsif TG_TABLE_NAME='gl_vouchers' and TG_OP<>'INSERT' then
                voucher := OLD.id;
                if OLD.company_id=tenant and exists(select 1 from public.gl_lines
                    where company_id=tenant and voucher_id=voucher and account_id=account) then
                    raise exception 'Quarantined inventory voucher cannot be changed' using errcode='23514';
                end if;
            end if;
            if TG_OP='DELETE' then return OLD; end if;
            return NEW;
        end $$;

        create or replace function public.test_inventory_transfer_document_guard() returns trigger
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        declare tenant uuid;
        begin
            if not public.test_inventory_restricted_session() then return null; end if;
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

        create function public.test_inventory_transfer_document_immutable() returns trigger
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        declare tenant uuid;
        begin
            if not public.test_inventory_restricted_session() then
                if TG_OP='DELETE' then return OLD; end if;
                return NEW;
            end if;
            tenant := public.tenali_current_company();
            if tenant is null or OLD.company_id is distinct from tenant
               or (TG_OP='UPDATE' and NEW.company_id is distinct from tenant) then
                raise exception 'Inventory transfer tenant context mismatch' using errcode='42501';
            end if;
            if public.test_inventory_fenced_account(tenant) is not null then
                raise exception 'Fenced transfer documents are immutable' using errcode='23514';
            end if;
            if TG_OP='DELETE' then return OLD; end if;
            return NEW;
        end $$;
        create trigger test_inventory_transfer_document_immutable
            before update or delete on public.stock_transfers
            for each row execute function public.test_inventory_transfer_document_immutable();
    """)


def downgrade():
    raise NotImplementedError("Restoring a bypassable inventory quarantine is unsafe")
