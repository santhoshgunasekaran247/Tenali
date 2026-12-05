"""Explicit reviewed unpaid zero-tax non-stock service purchase linkage."""
from alembic import op

revision = "075_purchase_gl_service"
down_revision = "074_sales_gl_service"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        create table purchase_gl_policies (
            company_id uuid primary key references companies(id),
            payable_account_id uuid not null,
            expense_account_id uuid not null,
            reviewed_by uuid not null references tenant_users(id),
            reviewed_at timestamptz not null default now(),
            active boolean not null default false,
            foreign key(company_id,payable_account_id) references gl_accounts(company_id,id),
            foreign key(company_id,expense_account_id) references gl_accounts(company_id,id),
            check(payable_account_id <> expense_account_id)
        );
        alter table purchase_gl_policies enable row level security;
        create policy purchase_gl_scope on purchase_gl_policies to tenali_runtime
            using(company_id=tenali_current_company()) with check(company_id=tenali_current_company());
        grant select on purchase_gl_policies to tenali_runtime;
        alter table purchases add column purchase_gl_voucher_id uuid;
        alter table purchases add column purchase_gl_service_attested boolean not null default false;
        alter table purchases add column purchase_gl_reviewed_by uuid;
        alter table purchases add constraint purchase_gl_voucher_fk
            foreign key(company_id,purchase_gl_voucher_id) references gl_vouchers(company_id,id);
        create unique index purchase_gl_voucher_unique on purchases(company_id,purchase_gl_voucher_id)
            where purchase_gl_voucher_id is not null;

        create function purchase_gl_policy_guard() returns trigger language plpgsql
            set search_path=pg_catalog,public,pg_temp as $$
        begin
            perform pg_advisory_xact_lock(hashtextextended('gl-period:' || coalesce(new.company_id,old.company_id)::text,0));
            perform 1 from companies where id=coalesce(new.company_id,old.company_id) for update;
            if TG_OP='DELETE' then
                if old.active then raise exception 'Active purchase policy is immutable'; end if;
                return old;
            end if;
            if TG_OP='UPDATE' and old.active then raise exception 'Active purchase policy is immutable'; end if;
            -- Advance the company row version at cutover so a stale repeatable-read
            -- purchase cannot miss activation after waiting for its company lock.
            if new.active then update companies set id=id where id=new.company_id; end if;
            if new.active and not exists(
                select 1 from tenant_memberships m join tenant_users u on u.id=m.user_id
                where m.company_id=new.company_id and m.user_id=new.reviewed_by and m.is_active and u.is_active
                  and m.role in ('owner','admin')
            ) then raise exception 'Purchase policy requires tenant owner or administrator review'; end if;
            if new.active and not exists(
                select 1 from gl_accounts a join gl_accounts b on b.company_id=a.company_id
                where a.company_id=new.company_id and a.id=new.payable_account_id and a.is_active
                  and a.account_type='liability' and b.id=new.expense_account_id and b.is_active and b.account_type='expense'
            ) then raise exception 'Purchase policy requires active tenant liability and expense accounts'; end if;
            return new;
        end $$;
        create trigger purchase_gl_policy_guard before insert or update or delete on purchase_gl_policies
            for each row execute function purchase_gl_policy_guard();

        create function purchase_gl_reviewer_allowed(tenant uuid, reviewer uuid) returns boolean
            language sql stable security definer set search_path=pg_catalog,public,pg_temp as $$
                select tenant=public.tenali_current_company() and exists(
                    select 1 from public.tenant_memberships m join public.tenant_users u on u.id=m.user_id
                    where m.company_id=tenant and m.user_id=reviewer
                      and m.is_active and u.is_active and m.role in ('owner','admin')
                )
            $$;
        revoke all on function purchase_gl_reviewer_allowed(uuid,uuid) from public;
        grant execute on function purchase_gl_reviewer_allowed(uuid,uuid) to tenali_runtime;

        create function purchase_gl_purchase_guard() returns trigger language plpgsql
            set search_path=pg_catalog,public,pg_temp as $$
        begin
            if TG_OP='DELETE' then
                if old.purchase_gl_service_attested or old.purchase_gl_voucher_id is not null then
                    raise exception 'Ledger-linked purchases cannot be deleted';
                end if;
                return old;
            end if;
            if TG_OP='INSERT' then
                perform 1 from companies where id=new.company_id for share;
                if exists(select 1 from purchase_gl_policies where company_id=new.company_id and active)
                   and not new.purchase_gl_service_attested then
                    raise exception 'Active purchase policy requires reviewed and linked service purchases';
                end if;
                if new.purchase_gl_service_attested and
                   purchase_gl_reviewer_allowed(new.company_id,new.purchase_gl_reviewed_by) is distinct from true then
                    raise exception 'Service purchase requires tenant owner or administrator review';
                end if;
                return new;
            end if;
            if old.purchase_gl_voucher_id is not null then
                if old.status='POSTED' and new.status='CANCELLED'
                   and new.cancelled_at>=old.purchase_date and length(trim(new.cancellation_reason))>0
                   and (to_jsonb(new)-array['status','cancelled_at','cancellation_reason']) =
                       (to_jsonb(old)-array['status','cancelled_at','cancellation_reason'])
                   and exists(select 1 from gl_vouchers v where v.company_id=old.company_id
                       and v.reversal_of=old.purchase_gl_voucher_id and v.posted
                       and v.source_type='purchase_service_cancellation' and v.source_id=old.id::text
                       and v.voucher_date=new.cancelled_at) then return new; end if;
                raise exception 'Ledger-linked purchases are immutable except for linked cancellation';
            end if;
            if new.purchase_gl_service_attested is distinct from old.purchase_gl_service_attested then
                raise exception 'Purchase service review cannot be retroactively changed';
            end if;
            if new.purchase_gl_reviewed_by is distinct from old.purchase_gl_reviewed_by then
                raise exception 'Purchase service reviewer cannot change';
            end if;
            if old.purchase_gl_service_attested and (
                new.purchase_gl_voucher_id is null or
                (to_jsonb(new)-'purchase_gl_voucher_id')<>(to_jsonb(old)-'purchase_gl_voucher_id')
            ) then raise exception 'Reviewed purchase only permits voucher attachment'; end if;
            if new.purchase_gl_voucher_id is not null and not old.purchase_gl_service_attested then
                raise exception 'Legacy purchases cannot be attached to this ledger';
            end if;
            return new;
        end $$;
        create trigger purchase_gl_purchase_guard before insert or update or delete on purchases
            for each row execute function purchase_gl_purchase_guard();

        create function purchase_gl_verify_purchase() returns trigger language plpgsql
            set search_path=pg_catalog,public,pg_temp as $$
        declare i purchases%rowtype; p purchase_gl_policies%rowtype; v gl_vouchers%rowtype;
        begin
            select * into i from purchases where id=new.id and company_id=new.company_id;
            if not found then return null; end if;
            if not i.purchase_gl_service_attested and i.purchase_gl_voucher_id is null then
                if TG_OP='INSERT' and exists(select 1 from purchase_gl_policies where company_id=i.company_id and active) then
                    raise exception 'Active purchase policy requires a linked voucher for every new purchase';
                end if;
                return null;
            end if;
            if current_setting('transaction_isolation')<>'read committed' then
                raise exception 'Purchase ledger requires read committed isolation';
            end if;
            select * into p from purchase_gl_policies where company_id=i.company_id;
            select * into v from gl_vouchers where company_id=i.company_id and id=i.purchase_gl_voucher_id;
            if not coalesce(p.active,false) or i.purchase_gl_service_attested is distinct from true
               or i.gst_total is distinct from 0 or i.amount_paid is distinct from 0
               or i.gst_review is not null or i.payment_status is distinct from 'UNPAID'
               or i.receipt_type is distinct from 'SERVICE' or i.receipt_status is distinct from 'PENDING'
               or i.received_at is not null or i.received_notes is not null
               or i.account_id is not null or nullif(i.payment_mode,'') is not null
               or (i.status='POSTED' and (i.cancelled_at is not null or i.cancellation_reason is not null))
               or (i.status is distinct from 'POSTED' and not coalesce(
                   i.status='CANCELLED' and length(trim(i.cancellation_reason))>0 and
                   exists(select 1 from gl_vouchers r where r.company_id=i.company_id
                       and r.reversal_of=i.purchase_gl_voucher_id and r.posted
                       and r.source_type='purchase_service_cancellation' and r.source_id=i.id::text
                       and r.voucher_date=i.cancelled_at),false))
               or i.total is null or i.subtotal is null or i.total<=0 or i.total<>i.subtotal
               or i.total<>round(i.total,2) or i.total>999999999999.99
               or jsonb_typeof(i.line_items) is distinct from 'array' or jsonb_array_length(i.line_items)=0
               or exists(select 1 from jsonb_array_elements(i.line_items) line
                    where nullif(line->>'product_id','') is not null or nullif(line->>'variant_id','') is not null
                       or coalesce((line->>'gst_rate')::numeric,-1)<>0
                       or coalesce((line->>'gst_amount')::numeric,-1)<>0
                       or coalesce((line->>'quantity')::numeric,0)<=0
                       or coalesce((line->>'rate')::numeric,-1)<0
                       or (line->>'taxable')::numeric<>round((line->>'quantity')::numeric*(line->>'rate')::numeric,2)
                       or coalesce((line->>'taxable')::numeric,-1)<0
                       or (line->>'taxable')::numeric<>round((line->>'taxable')::numeric,2))
               or coalesce((select sum((line->>'taxable')::numeric) from jsonb_array_elements(i.line_items) line),-1)<>i.subtotal
               or exists(select 1 from purchase_payments where company_id=i.company_id and purchase_id=i.id)
               or exists(select 1 from account_transactions where company_id=i.company_id and source_type='purchase' and source_id=i.id)
               or exists(select 1 from stock_movements where company_id=i.company_id
                         and reference_type in ('purchase_receipt','purchase_cancellation') and reference_id=i.id)
               or v.posted is distinct from true or v.source_type is distinct from 'purchase_service'
               or v.source_id is distinct from i.id::text or v.voucher_date is distinct from i.purchase_date
               or v.reversal_of is not null
               or (select count(*) from gl_lines where company_id=i.company_id and voucher_id=v.id)<>2
               or not exists(select 1 from gl_lines where company_id=i.company_id and voucher_id=v.id
                   and account_id=p.expense_account_id and debit=i.total and credit=0)
               or not exists(select 1 from gl_lines where company_id=i.company_id and voucher_id=v.id
                   and account_id=p.payable_account_id and credit=i.total and debit=0) then
                raise exception 'Invalid reviewed service purchase ledger linkage';
            end if;
            return null;
        end $$;
        create constraint trigger purchase_gl_verify_purchase after insert or update on purchases
            deferrable initially deferred for each row execute function purchase_gl_verify_purchase();

        create function purchase_gl_verify_voucher() returns trigger language plpgsql
            set search_path=pg_catalog,public,pg_temp as $$
        declare v gl_vouchers%rowtype;
        begin
            select * into v from gl_vouchers where company_id=new.company_id and id=new.id;
            if not v.posted then return null; end if;
            if v.source_type='purchase_service' and not exists(
                select 1 from purchases i where i.company_id=v.company_id and i.id::text=v.source_id
                    and i.purchase_gl_voucher_id=v.id
            ) then raise exception 'Purchase voucher requires its linked purchase'; end if;
            if v.source_type='purchase_service_cancellation' and not exists(
                select 1 from purchases i where i.company_id=v.company_id and i.id::text=v.source_id
                    and i.purchase_gl_voucher_id=v.reversal_of and i.status='CANCELLED' and i.cancelled_at=v.voucher_date
            ) then raise exception 'Purchase reversal requires its cancelled purchase'; end if;
            if v.reversal_of is not null and exists(
                select 1 from purchases i where i.company_id=v.company_id and i.purchase_gl_voucher_id=v.reversal_of
            ) and (v.source_type<>'purchase_service_cancellation' or not exists(
                select 1 from purchases i where i.company_id=v.company_id and i.id::text=v.source_id
                    and i.purchase_gl_voucher_id=v.reversal_of and i.status='CANCELLED' and i.cancelled_at=v.voucher_date
            )) then raise exception 'Linked purchase vouchers require purchase cancellation'; end if;
            return null;
        end $$;
        create constraint trigger purchase_gl_verify_voucher after update of posted on gl_vouchers
            deferrable initially deferred for each row execute function purchase_gl_verify_voucher();

        create function purchase_gl_related_guard() returns trigger language plpgsql
            set search_path=pg_catalog,public,pg_temp as $$
        declare item record; target uuid; tenant uuid;
        begin
            for item in select * from (
                select case when TG_OP<>'INSERT' then to_jsonb(old) else null end as data
                union all select case when TG_OP<>'DELETE' then to_jsonb(new) else null end
            ) candidates where data is not null loop
                target:=null; tenant:=(item.data->>'company_id')::uuid;
                if TG_TABLE_NAME='purchase_payments' then
                    target:=nullif(item.data->>'purchase_id','')::uuid;
                elsif TG_TABLE_NAME='stock_movements' and item.data->>'reference_type' in ('purchase_receipt','purchase_cancellation') then
                    target:=nullif(item.data->>'reference_id','')::uuid;
                elsif item.data->>'source_type'='purchase' then
                    target:=nullif(item.data->>'source_id','')::uuid;
                elsif item.data->>'source_type'='purchase_payment' then
                    select purchase_id into target from purchase_payments
                        where company_id=tenant and id=nullif(item.data->>'source_id','')::uuid;
                end if;
                if target is not null then
                    perform 1 from purchases where company_id=tenant and id=target for update;
                    if exists(select 1 from purchases where company_id=tenant and id=target
                              and (purchase_gl_service_attested or purchase_gl_voucher_id is not null)) then
                        raise exception 'Payments and stock on ledger-linked service purchases are unsupported';
                    end if;
                end if;
            end loop;
            if TG_OP='DELETE' then return old; end if;
            return new;
        end $$;
        create trigger purchase_gl_related_guard before insert or update or delete on purchase_payments
            for each row execute function purchase_gl_related_guard();
        create trigger purchase_gl_related_guard before insert or update or delete on account_transactions
            for each row execute function purchase_gl_related_guard();
        create trigger purchase_gl_related_guard before insert or update or delete on stock_movements
            for each row execute function purchase_gl_related_guard();
    """)


def downgrade():
    raise NotImplementedError("Purchase ledger links must not be discarded")
