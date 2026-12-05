"""Fence runtime cancellation of unlinked goods or taxable legacy documents."""
from alembic import op

revision = "086_legacy_return_fence"
down_revision = "085_inventory_runtime_fence"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        create function legacy_return_tax_line(line jsonb) returns boolean
        language plpgsql immutable set search_path=pg_catalog,public,pg_temp as $$
        declare field text; amount numeric;
        begin
            foreach field in array array['cgst','sgst','igst','gst_amount','gst_rate'] loop
                if line->>field is not null then
                    begin
                        amount := (line->>field)::numeric;
                    exception when invalid_text_representation or numeric_value_out_of_range then
                        return true;
                    end;
                    if amount <> 0 then return true; end if;
                end if;
            end loop;
            return false;
        end $$;

        create function legacy_return_statement_lock() returns trigger
        language plpgsql set search_path=pg_catalog,public,pg_temp as $$
        declare tenant uuid;
        begin
            if current_user <> 'tenali_runtime' then return null; end if;
            tenant := public.tenali_current_company();
            if tenant is null then raise exception 'Tenant context required for document writes'; end if;
            perform pg_advisory_xact_lock(hashtextextended('gl-period:' || tenant::text,0));
            perform 1 from public.companies where id=tenant for share;
            return null;
        end $$;

        create function legacy_return_invoice_guard() returns trigger
        language plpgsql set search_path=pg_catalog,public,pg_temp as $$
        declare old_goods boolean; new_goods boolean; movement boolean;
        begin
            if current_user <> 'tenali_runtime' or OLD.sales_gl_voucher_id is not null
               or not exists(select 1 from public.sales_gl_policies
                             where company_id=OLD.company_id and active) then return NEW; end if;
            select exists(select 1 from public.stock_movements
                where company_id=OLD.company_id and reference_type='invoice' and reference_id=OLD.id)
                into movement;
            select movement or coalesce(OLD.gst_total,0)<>0 or exists(
                select 1 from jsonb_array_elements(case
                    when jsonb_typeof(OLD.document_data->'lines')='array'
                    then OLD.document_data->'lines' else '[]'::jsonb end) line
                where nullif(line->>'product_id','') is not null or nullif(line->>'variant_id','') is not null
                   or public.legacy_return_tax_line(line))
                into old_goods;
            select movement or coalesce(NEW.gst_total,0)<>0 or exists(
                select 1 from jsonb_array_elements(case
                    when jsonb_typeof(NEW.document_data->'lines')='array'
                    then NEW.document_data->'lines' else '[]'::jsonb end) line
                where nullif(line->>'product_id','') is not null or nullif(line->>'variant_id','') is not null
                   or public.legacy_return_tax_line(line))
                into new_goods;
            if (movement and NEW.id is distinct from OLD.id)
               or (OLD.status is distinct from 'CANCELLED' and NEW.status='CANCELLED'
                and (old_goods or new_goods)) or (old_goods and not new_goods) then
                raise exception 'Legacy goods or taxable cancellation is unsupported while the sales policy is active'
                    using errcode='23514';
            end if;
            return NEW;
        end $$;

        create function legacy_return_purchase_guard() returns trigger
        language plpgsql set search_path=pg_catalog,public,pg_temp as $$
        declare old_goods boolean; new_goods boolean;
        begin
            if current_user <> 'tenali_runtime' or OLD.purchase_gl_voucher_id is not null
               or not exists(select 1 from public.purchase_gl_policies
                             where company_id=OLD.company_id and active) then return NEW; end if;
            select OLD.receipt_type is distinct from 'SERVICE' or coalesce(OLD.gst_total,0)<>0 or exists(
                select 1 from jsonb_array_elements(case
                    when jsonb_typeof(OLD.line_items)='array'
                    then OLD.line_items else '[]'::jsonb end) line
                where nullif(line->>'product_id','') is not null or nullif(line->>'variant_id','') is not null
                   or public.legacy_return_tax_line(line))
                into old_goods;
            select NEW.receipt_type is distinct from 'SERVICE' or coalesce(NEW.gst_total,0)<>0 or exists(
                select 1 from jsonb_array_elements(case
                    when jsonb_typeof(NEW.line_items)='array'
                    then NEW.line_items else '[]'::jsonb end) line
                where nullif(line->>'product_id','') is not null or nullif(line->>'variant_id','') is not null
                   or public.legacy_return_tax_line(line))
                into new_goods;
            if (OLD.status is distinct from 'CANCELLED' and NEW.status='CANCELLED'
                and (old_goods or new_goods)) or (old_goods and not new_goods) then
                raise exception 'Legacy goods or taxable cancellation is unsupported while the purchase policy is active'
                    using errcode='23514';
            end if;
            return NEW;
        end $$;

        create function legacy_return_stock_guard() returns trigger
        language plpgsql set search_path=pg_catalog,public,pg_temp as $$
        begin
            if current_user='tenali_runtime' and OLD.reference_type='invoice'
               and OLD.reference_id is not null
               and (TG_OP='DELETE' or NEW.reference_type is distinct from OLD.reference_type
                    or NEW.reference_id is distinct from OLD.reference_id
                    or NEW.company_id is distinct from OLD.company_id)
               and exists(select 1 from public.sales_gl_policies where company_id=OLD.company_id and active)
               and exists(select 1 from public.invoices where company_id=OLD.company_id
                          and id=OLD.reference_id and sales_gl_voucher_id is null) then
                raise exception 'Legacy invoice stock evidence cannot be removed while the sales policy is active'
                    using errcode='23514';
            end if;
            if TG_OP='DELETE' then return OLD; end if;
            return NEW;
        end $$;

        create function legacy_return_sales_policy_lock() returns trigger
        language plpgsql set search_path=pg_catalog,public,pg_temp as $$
        begin
            perform pg_advisory_xact_lock(hashtextextended(
                'gl-period:' || coalesce(NEW.company_id,OLD.company_id)::text,0));
            if TG_OP='DELETE' then return OLD; end if;
            return NEW;
        end $$;

        create trigger legacy_return_invoice_statement before update of id,status,document_data,gst_total on invoices
            for each statement execute function legacy_return_statement_lock();
        create trigger legacy_return_purchase_statement before update of status,receipt_type,line_items,gst_total on purchases
            for each statement execute function legacy_return_statement_lock();
        create trigger legacy_return_stock_statement before update of reference_type,reference_id,company_id or delete on stock_movements
            for each statement execute function legacy_return_statement_lock();
        create trigger legacy_return_invoice_row before update on invoices
            for each row execute function legacy_return_invoice_guard();
        create trigger legacy_return_purchase_row before update on purchases
            for each row execute function legacy_return_purchase_guard();
        create trigger legacy_return_stock_row before update or delete on stock_movements
            for each row execute function legacy_return_stock_guard();
        create trigger legacy_return_sales_policy_period before insert or update or delete on sales_gl_policies
            for each row execute function legacy_return_sales_policy_lock();
    """)


def downgrade():
    op.execute("""
        drop trigger legacy_return_sales_policy_period on sales_gl_policies;
        drop trigger legacy_return_stock_row on stock_movements;
        drop trigger legacy_return_purchase_row on purchases;
        drop trigger legacy_return_invoice_row on invoices;
        drop trigger legacy_return_stock_statement on stock_movements;
        drop trigger legacy_return_purchase_statement on purchases;
        drop trigger legacy_return_invoice_statement on invoices;
        drop function legacy_return_stock_guard();
        drop function legacy_return_sales_policy_lock();
        drop function legacy_return_purchase_guard();
        drop function legacy_return_invoice_guard();
        drop function legacy_return_statement_lock();
        drop function legacy_return_tax_line(jsonb);
    """)
