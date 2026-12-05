"""Preserve GST retry protection without breaking unrelated posting-request writes."""
from alembic import op

revision = "100_purchase_retry_guard_fix"
down_revision = "099_test_inventory_writer_fence"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        create or replace function public.test_purchase_gst_immutable() returns trigger
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        begin
            if TG_TABLE_NAME='test_purchase_gst_links' then
                raise exception 'Test purchase GST links are immutable' using errcode='23514';
            end if;
            if TG_TABLE_NAME='purchases' then
              if exists(
                select 1 from public.test_purchase_gst_links where company_id=OLD.company_id and purchase_id=OLD.id
              ) then
                if TG_OP='UPDATE' and OLD.status='POSTED' and NEW.status='CANCELLED'
                   and not exists(select 1 from public.purchase_payments p
                       left join public.account_transactions t
                         on t.company_id=p.company_id and t.id=p.reversed_by_transaction_id
                       where p.company_id=OLD.company_id and p.purchase_id=OLD.id
                         and (p.reversed_at is null or t.id is null or t.transaction_date>NEW.cancelled_at))
                   and NEW.cancelled_at>=OLD.purchase_date and nullif(btrim(NEW.cancellation_reason),'') is not null
                   and (to_jsonb(NEW)-array['status','cancelled_at','cancellation_reason']) =
                       (to_jsonb(OLD)-array['status','cancelled_at','cancellation_reason'])
                   and exists(select 1 from public.test_purchase_gst_links l join public.gl_vouchers v
                       on v.company_id=l.company_id and v.reversal_of=l.voucher_id
                       where l.company_id=OLD.company_id and l.purchase_id=OLD.id and v.posted
                         and v.source_type='test_purchase_gst_cancellation' and v.source_id=OLD.id::text
                         and v.voucher_date=NEW.cancelled_at) then return NEW; end if;
                if TG_OP='UPDATE' and OLD.status='POSTED' and NEW.status='POSTED'
                   and current_setting('transaction_isolation')='read committed'
                   and public.test_purchase_gst_payment_authorized(OLD.company_id)
                   and (to_jsonb(NEW)-array['amount_paid','payment_status']) =
                       (to_jsonb(OLD)-array['amount_paid','payment_status']) then return NEW; end if;
                raise exception 'Test GST purchases require linked payments or unpaid cancellation' using errcode='23514';
              end if;
            end if;
            if TG_TABLE_NAME='posting_requests' then
                if OLD.operation='purchase' and exists(
                    select 1 from public.test_purchase_gst_links where company_id=OLD.company_id
                      and purchase_id::text=OLD.response->>'id'
                ) then raise exception 'Test GST purchase retry history is immutable' using errcode='23514'; end if;
            end if;
            if TG_OP='DELETE' then return OLD; end if;
            return NEW;
        end $$;
    """)


def downgrade():
    # Keep the corrected trigger when downgrading; it preserves the same protections.
    pass
