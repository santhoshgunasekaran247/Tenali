"""Bind experimental service purchases to immutable original retry responses."""
from alembic import op

revision = "091_purchase_retry_integrity"
down_revision = "090_purchase_duplicate_guard"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        do $$ begin
            if current_setting('transaction_isolation') <> 'read committed' then
                raise exception 'Purchase retry migration requires read committed isolation';
            end if;
        end $$;
        lock table public.purchases in share row exclusive mode;
        do $$ begin
            if exists(select 1 from public.purchases
                      where purchase_gl_service_attested or purchase_gl_voucher_id is not null) then
                raise exception 'Existing service purchases need a reviewed retry-history migration';
            end if;
        end $$;

        create unique index purchase_service_retry_tenant_id on public.purchases(company_id,id);
        create table public.purchase_service_retry_links (
            company_id uuid not null,
            purchase_id uuid not null,
            operation text not null default 'purchase' check(operation='purchase'),
            request_key text not null check(length(request_key)>0),
            payload_hash text not null check(payload_hash ~ '^[0-9a-f]{64}$'),
            evidence_version smallint not null default 1 check(evidence_version=1),
            request_body text not null,
            response jsonb not null,
            primary key(company_id,purchase_id),
            unique(company_id,request_key),
            foreign key(company_id,purchase_id) references public.purchases(company_id,id),
            foreign key(company_id,operation,request_key)
                references public.posting_requests(company_id,operation,request_key)
        );
        alter table public.purchase_service_retry_links enable row level security;
        create policy purchase_service_retry_scope on public.purchase_service_retry_links
            to tenali_runtime using(company_id=public.tenali_current_company())
            with check(company_id=public.tenali_current_company());
        revoke all on public.purchase_service_retry_links from public,tenali_runtime;
        -- The original request can contain attachment contents, so runtime cannot read it back.
        grant select(company_id,purchase_id,operation,request_key,payload_hash,evidence_version,response),
            insert on public.purchase_service_retry_links to tenali_runtime;

        create function public.purchase_service_retry_link_guard() returns trigger
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        declare p public.purchases%rowtype; saved public.posting_requests%rowtype;
                vendor text; store_code text; expected jsonb; request jsonb;
        begin
            if TG_OP<>'INSERT' then
                raise exception 'Service purchase retry links are immutable' using errcode='23514';
            end if;
            begin
                request := NEW.request_body::jsonb;
            exception when others then
                raise exception 'Service purchase retry request is not valid JSON' using errcode='23514';
            end;
            select * into p from public.purchases
                where company_id=NEW.company_id and id=NEW.purchase_id;
            select * into saved from public.posting_requests
                where company_id=NEW.company_id and operation='purchase' and request_key=NEW.request_key;
            select legal_name into vendor from public.parties
                where company_id=NEW.company_id and id=p.vendor_party_id;
            select code into store_code from public.stores
                where company_id=NEW.company_id and id=p.store_id;
            expected := jsonb_build_object(
                'id',p.id, 'company_id',p.company_id, 'store_id',p.store_id,
                'voucher_number',p.voucher_number, 'vendor_party_id',p.vendor_party_id,
                'bill_number',p.bill_number, 'purchase_date',p.purchase_date,
                'subtotal',p.subtotal, 'gst_total',p.gst_total, 'total',p.total,
                'amount_paid',p.amount_paid, 'payment_status',p.payment_status,
                'payment_mode',p.payment_mode, 'account_id',p.account_id,
                'reference',p.reference, 'due_date',p.due_date, 'notes',p.notes,
                'receipt_type',p.receipt_type, 'receipt_status',p.receipt_status,
                'received_at',p.received_at, 'received_notes',p.received_notes,
                'status',p.status, 'line_items',p.line_items, 'created_at',p.created_at,
                'purchase_gl_voucher_id',p.purchase_gl_voucher_id,
                'vendor_name',vendor, 'store_code',store_code,
                'balance_amount',p.total-p.amount_paid
            );
            if p.id is null or p.purchase_gl_service_attested is distinct from true
               or p.purchase_gl_voucher_id is null or p.status is distinct from 'POSTED'
               or p.amount_paid is distinct from 0 or vendor is null or store_code is null
               or saved.payload_hash is distinct from NEW.payload_hash
               -- The saved hash must be the hash of the stored request, and that request must be this purchase.
               or encode(sha256(convert_to(NEW.request_body,'UTF8')),'hex') is distinct from NEW.payload_hash
               or request->>'idempotency_key' is distinct from NEW.request_key
               or request->>'vendor_party_id' is distinct from p.vendor_party_id::text
               or coalesce(request->>'store_id',p.store_id::text) is distinct from p.store_id::text
               or coalesce(request->>'purchase_date',to_char(p.purchase_date,'YYYY-MM-DD'))
                   is distinct from to_char(p.purchase_date,'YYYY-MM-DD')
               or request->>'due_date' is distinct from to_char(p.due_date,'YYYY-MM-DD')
               or request->>'bill_number' is distinct from p.bill_number
               or request->>'reference' is distinct from p.reference
               or request->>'notes' is distinct from p.notes
               or request->>'receipt_type' is distinct from p.receipt_type
               or request->'purchase_gl_service_attestation' is distinct from 'true'::jsonb
               or (case when jsonb_typeof(request->'lines')='array' and jsonb_typeof(p.line_items)='array'
                    then jsonb_array_length(request->'lines')<>jsonb_array_length(p.line_items)
                      or exists(
                        select 1 from jsonb_array_elements(request->'lines') with ordinality sent(line,n)
                        join jsonb_array_elements(p.line_items) with ordinality kept(line,n) using(n)
                        where sent.line->>'description' is distinct from kept.line->>'description'
                           or (sent.line->>'quantity')::numeric is distinct from (kept.line->>'quantity')::numeric
                           or (sent.line->>'rate')::numeric is distinct from (kept.line->>'rate')::numeric)
                    else true end)
               or saved.response is distinct from NEW.response
               or (NEW.response-array['gst_review','created_at']) is distinct from (expected-'created_at')
               or nullif(NEW.response->>'created_at','')::timestamptz is distinct from p.created_at
               or (NEW.response ? 'gst_review' and NEW.response->'gst_review' is distinct from 'null'::jsonb) then
                raise exception 'Service purchase retry response does not match its original purchase'
                    using errcode='23514';
            end if;
            return NEW;
        end $$;
        create trigger purchase_service_retry_link_guard
            before insert or update or delete on public.purchase_service_retry_links
            for each row execute function public.purchase_service_retry_link_guard();

        create function public.purchase_service_retry_request_guard() returns trigger
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        begin
            if TG_OP<>'INSERT' and OLD.operation='purchase' and exists(
                select 1 from public.purchase_service_retry_links
                where company_id=OLD.company_id and request_key=OLD.request_key
            ) then
                raise exception 'Linked purchase retry responses are immutable' using errcode='23514';
            end if;
            if TG_OP='DELETE' then return OLD; end if;
            return NEW;
        end $$;
        create trigger purchase_service_retry_request_guard
            before update or delete on public.posting_requests
            for each row execute function public.purchase_service_retry_request_guard();

        create function public.purchase_service_retry_verify() returns trigger
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        begin
            if TG_TABLE_NAME='purchases' then
                if NEW.purchase_gl_service_attested and not exists(
                    select 1 from public.purchase_service_retry_links
                    where company_id=NEW.company_id and purchase_id=NEW.id
                ) then
                    raise exception 'Service purchase requires original retry evidence' using errcode='23514';
                end if;
            elsif NEW.operation='purchase' and exists(
                select 1 from public.purchase_gl_policies where company_id=NEW.company_id and active
            ) and not exists(
                select 1 from public.purchase_service_retry_links
                where company_id=NEW.company_id and request_key=NEW.request_key
            ) then
                raise exception 'Purchase retry response requires its original service purchase'
                    using errcode='23514';
            end if;
            return null;
        end $$;
        create constraint trigger purchase_service_retry_verify_purchase
            after insert on public.purchases deferrable initially deferred
            for each row execute function public.purchase_service_retry_verify();
        create constraint trigger purchase_service_retry_verify_request
            after insert on public.posting_requests deferrable initially deferred
            for each row execute function public.purchase_service_retry_verify();
    """)


def downgrade():
    raise NotImplementedError("Service purchase retry evidence must be preserved")
