"""Narrow, opt-in service sales linkage; no historical import."""
from alembic import op

revision = "074_sales_gl_service"
down_revision = "073_cash_gl_mapping"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        create table sales_gl_policies (
            company_id uuid primary key references companies(id),
            receivable_account_id uuid not null,
            revenue_account_id uuid not null,
            reviewed_by uuid not null references tenant_users(id),
            reviewed_at timestamptz not null default now(),
            service_only boolean not null check (service_only),
            zero_tax_only boolean not null check (zero_tax_only),
            active boolean not null default false,
            foreign key(company_id,receivable_account_id) references gl_accounts(company_id,id),
            foreign key(company_id,revenue_account_id) references gl_accounts(company_id,id),
            check(receivable_account_id <> revenue_account_id)
        );
        alter table sales_gl_policies enable row level security;
        create policy sales_gl_scope on sales_gl_policies to tenali_runtime
            using (company_id=tenali_current_company()) with check (company_id=tenali_current_company());
        grant select on sales_gl_policies to tenali_runtime;

        alter table invoices add column sales_gl_voucher_id uuid;
        alter table invoices add column sales_gl_service_attested boolean not null default false;
        alter table invoices add constraint sales_gl_voucher_fk
            foreign key(company_id,sales_gl_voucher_id) references gl_vouchers(company_id,id);
        create unique index sales_gl_invoice_voucher on invoices(company_id,sales_gl_voucher_id)
            where sales_gl_voucher_id is not null;

        create function sales_gl_policy_guard() returns trigger language plpgsql as $$
        begin
            perform 1 from companies where id=coalesce(new.company_id,old.company_id) for update;
            if TG_OP='DELETE' then
                if old.active then raise exception 'Active sales policy is immutable'; end if;
                return old;
            end if;
            if TG_OP='UPDATE' and old.active then
                raise exception 'Active sales policy is immutable';
            end if;
            if new.active and not exists(
                select 1 from tenant_memberships m join tenant_users u on u.id=m.user_id
                where m.company_id=new.company_id and m.user_id=new.reviewed_by
                  and m.is_active and u.is_active and m.role in ('owner','admin')
            ) then raise exception 'Sales policy requires a tenant owner or administrator review'; end if;
            if new.active and not exists(
                select 1 from gl_accounts a join gl_accounts b on b.company_id=a.company_id
                where a.company_id=new.company_id and a.id=new.receivable_account_id and a.is_active
                  and a.account_type='asset' and b.id=new.revenue_account_id and b.is_active and b.account_type='income'
            ) then raise exception 'Sales policy requires active tenant asset and income accounts'; end if;
            if new.active then update companies set id=id where id=new.company_id; end if;
            return new;
        end $$;
        create trigger sales_gl_policy_guard before insert or update or delete on sales_gl_policies
            for each row execute function sales_gl_policy_guard();

        create function sales_gl_invoice_guard() returns trigger language plpgsql as $$
        declare active_policy boolean;
        begin
            if TG_OP='DELETE' then
                if old.sales_gl_voucher_id is not null then
                    raise exception 'Ledger-linked invoices cannot be deleted';
                end if;
                return old;
            end if;
            if TG_OP='INSERT' then
                perform 1 from companies where id=new.company_id for share;
                return new;
            end if;
            if old.sales_gl_voucher_id is not null then
                if old.status='POSTED' and new.status='CANCELLED'
                   and (to_jsonb(new)-array['status','cancelled_at','cancellation_reason']) =
                       (to_jsonb(old)-array['status','cancelled_at','cancellation_reason'])
                   and exists(select 1 from gl_vouchers v where v.company_id=old.company_id
                       and v.reversal_of=old.sales_gl_voucher_id and v.posted
                       and v.source_type='sales_invoice_cancellation' and v.source_id=old.id::text
                       and v.voucher_date=new.cancelled_at) then return new; end if;
                raise exception 'Ledger-linked invoice is immutable except for its linked cancellation';
            end if;
            if new.sales_gl_voucher_id is not null then
                select active into active_policy from sales_gl_policies where company_id=new.company_id;
                if not coalesce(active_policy,false) or old.status <> 'POSTED' or new.status <> 'POSTED' or
                   (to_jsonb(new)-array['sales_gl_voucher_id','sales_gl_service_attested']) <>
                   (to_jsonb(old)-array['sales_gl_voucher_id','sales_gl_service_attested']) then
                    raise exception 'Invalid sales voucher attachment';
                end if;
            end if;
            return new;
        end $$;
        create trigger sales_gl_invoice_guard before insert or update or delete on invoices
            for each row execute function sales_gl_invoice_guard();

        create function sales_gl_verify_invoice() returns trigger language plpgsql as $$
        declare i invoices%rowtype; p sales_gl_policies%rowtype; v gl_vouchers%rowtype;
        begin
            select * into i from invoices where id=new.id and company_id=new.company_id;
            if not found then return null; end if;
            select * into p from sales_gl_policies where company_id=i.company_id;
            if i.sales_gl_voucher_id is null then
                if TG_OP='INSERT' and coalesce(p.active,false) then raise exception 'Active sales ledger requires an invoice voucher'; end if;
                return null;
            end if;
            if current_setting('transaction_isolation') <> 'read committed' then
                raise exception 'Service sales ledger requires read committed isolation';
            end if;
            select * into v from gl_vouchers where company_id=i.company_id and id=i.sales_gl_voucher_id;
            if not coalesce(p.active,false) or i.sales_gl_service_attested is distinct from true
               or i.gst_total is distinct from 0 or i.amount_received is distinct from 0
               or i.total is null or i.subtotal is null or i.total<=0 or i.total<>i.subtotal
               or i.document_data is null or jsonb_typeof(i.document_data->'lines') is distinct from 'array'
               or jsonb_array_length(coalesce(i.document_data->'lines','[]'::jsonb))=0
               or exists(select 1 from jsonb_array_elements(i.document_data->'lines') line
                    where nullif(line->>'product_id','') is not null or nullif(line->>'variant_id','') is not null
                       or coalesce((line->>'taxable')::numeric,-1)<0
                       or coalesce((line->>'cgst')::numeric,-1)<>0
                       or coalesce((line->>'sgst')::numeric,-1)<>0
                       or coalesce((line->>'igst')::numeric,-1)<>0)
               or coalesce((select sum((line->>'taxable')::numeric) from jsonb_array_elements(i.document_data->'lines') line),-1)<>i.subtotal
               or exists(select 1 from account_transactions t where t.company_id=i.company_id
                         and t.source_type='invoice' and t.source_id=i.id)
               or exists(select 1 from receivable_payments rp join receivables r on r.id=rp.receivable_id
                         where rp.company_id=i.company_id and r.company_id=i.company_id and r.invoice_id=i.id)
               or exists(select 1 from stock_movements m where m.company_id=i.company_id
                         and m.reference_type in ('invoice','invoice_cancellation') and m.reference_id=i.id)
               or v.posted is distinct from true or v.source_type is distinct from 'sales_invoice'
               or v.source_id is distinct from i.id::text
               or v.voucher_date is distinct from i.invoice_date or v.reversal_of is not null
               or (select count(*) from gl_lines where company_id=i.company_id and voucher_id=v.id)<>2
               or not exists(select 1 from gl_lines where company_id=i.company_id and voucher_id=v.id
                   and account_id=p.receivable_account_id and debit=i.total and credit=0)
               or not exists(select 1 from gl_lines where company_id=i.company_id and voucher_id=v.id
                   and account_id=p.revenue_account_id and credit=i.total and debit=0) then
                raise exception 'Invalid service invoice ledger linkage';
            end if;
            return null;
        end $$;
        create constraint trigger sales_gl_verify_invoice after insert or update on invoices
            deferrable initially deferred for each row execute function sales_gl_verify_invoice();

        create function sales_gl_verify_voucher() returns trigger language plpgsql as $$
        declare v gl_vouchers%rowtype;
        begin
            select * into v from gl_vouchers where company_id=new.company_id and id=new.id;
            if not v.posted then return null; end if;
            if v.source_type='sales_invoice' and not exists(
                select 1 from invoices i where i.company_id=v.company_id and i.id::text=v.source_id
                    and i.sales_gl_voucher_id=v.id
            ) then raise exception 'Sales voucher requires its linked invoice'; end if;
            if v.source_type='sales_invoice_cancellation' and not exists(
                select 1 from invoices i where i.company_id=v.company_id and i.id::text=v.source_id
                    and i.sales_gl_voucher_id=v.reversal_of and i.status='CANCELLED'
                    and i.cancelled_at=v.voucher_date
            ) then raise exception 'Sales reversal requires its cancelled invoice'; end if;
            if v.reversal_of is not null and exists(
                select 1 from invoices i where i.company_id=v.company_id and i.sales_gl_voucher_id=v.reversal_of
            ) and (v.source_type <> 'sales_invoice_cancellation' or not exists(
                select 1 from invoices i where i.company_id=v.company_id and i.id::text=v.source_id
                    and i.sales_gl_voucher_id=v.reversal_of and i.status='CANCELLED'
                    and i.cancelled_at=v.voucher_date
            )) then raise exception 'Linked sales vouchers may only be reversed by invoice cancellation'; end if;
            return null;
        end $$;
        create constraint trigger sales_gl_verify_voucher after update of posted on gl_vouchers
            deferrable initially deferred for each row execute function sales_gl_verify_voucher();

        create function sales_gl_payment_guard() returns trigger language plpgsql as $$
        declare item record; target uuid;
        begin
            for item in select * from (
                select case when TG_OP <> 'INSERT' then to_jsonb(old) else null end as data
                union all select case when TG_OP <> 'DELETE' then to_jsonb(new) else null end
            ) candidates where data is not null loop
                target := null;
                if TG_TABLE_NAME='receivable_payments' then
                    select invoice_id into target from receivables
                        where id=(item.data->>'receivable_id')::uuid and company_id=(item.data->>'company_id')::uuid;
                elsif TG_TABLE_NAME='stock_movements' and item.data->>'reference_type' in ('invoice','invoice_cancellation') then
                    target := nullif(item.data->>'reference_id','')::uuid;
                elsif item.data->>'source_type'='invoice' then
                    target := nullif(item.data->>'source_id','')::uuid;
                elsif item.data->>'source_type'='receivable_payment' then
                    select r.invoice_id into target from receivable_payments p join receivables r on r.id=p.receivable_id
                        where p.id=nullif(item.data->>'source_id','')::uuid and p.company_id=(item.data->>'company_id')::uuid;
                end if;
                if target is not null then
                    perform 1 from invoices where id=target and company_id=(item.data->>'company_id')::uuid for update;
                    if exists(select 1 from invoices where id=target and company_id=(item.data->>'company_id')::uuid
                              and sales_gl_voucher_id is not null) then
                        raise exception 'Payments on ledger-linked invoices are unsupported';
                    end if;
                end if;
            end loop;
            if TG_OP='DELETE' then return old; end if;
            return new;
        end $$;
        create trigger sales_gl_payment_guard before insert or update or delete on receivable_payments
            for each row execute function sales_gl_payment_guard();
        create trigger sales_gl_payment_guard before insert or update or delete on account_transactions
            for each row execute function sales_gl_payment_guard();
        create trigger sales_gl_stock_guard before insert or update or delete on stock_movements
            for each row execute function sales_gl_payment_guard();

        create function sales_gl_receivable_guard() returns trigger language plpgsql as $$
        declare target uuid; company uuid;
        begin
            if TG_OP='UPDATE' and new.invoice_id is distinct from old.invoice_id and new.invoice_id is not null then
                perform 1 from invoices where id=new.invoice_id and company_id=new.company_id for update;
                if exists(select 1 from invoices where id=new.invoice_id and company_id=new.company_id
                          and sales_gl_voucher_id is not null) then
                    raise exception 'Receivable cannot be attached to a ledger-linked invoice';
                end if;
            end if;
            if TG_OP='INSERT' then target := new.invoice_id; company := new.company_id;
            else target := old.invoice_id; company := old.company_id; end if;
            if target is not null then
                perform 1 from invoices where id=target and company_id=company for update;
                if exists(select 1 from invoices where id=target and company_id=company and sales_gl_voucher_id is not null) then
                    if TG_OP in ('INSERT','DELETE') or new.invoice_id is distinct from old.invoice_id
                       or new.company_id is distinct from old.company_id or new.amount_due is distinct from old.amount_due
                       or new.amount_received is distinct from old.amount_received
                       or (new.status is distinct from old.status and not (
                           new.status='SETTLED' and exists(
                               select 1 from invoices i join gl_vouchers v
                                 on v.company_id=i.company_id and v.reversal_of=i.sales_gl_voucher_id
                               where i.id=target and i.company_id=company and v.posted
                                 and v.source_type='sales_invoice_cancellation' and v.source_id=i.id::text
                           ))) then
                        raise exception 'This receivable mutation is unsupported for a ledger-linked invoice';
                    end if;
                end if;
            end if;
            if TG_OP='DELETE' then return old; end if;
            return new;
        end $$;
        create trigger sales_gl_receivable_guard before insert or update or delete on receivables
            for each row execute function sales_gl_receivable_guard();
    """)


def downgrade():
    raise NotImplementedError("Sales ledger links must not be discarded")
