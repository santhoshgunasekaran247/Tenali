"""Store non-posting expense category approvals and zero-tax draft reviews."""
from alembic import op

revision = "080_expense_gl_review"
down_revision = "079_expense_gl_fence"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        create table expense_gl_test_allowlist (
            company_id uuid primary key references companies(id),
            reason text not null check(length(btrim(reason)) between 1 and 500)
        );
        revoke all on expense_gl_test_allowlist from public,tenali_runtime;
        create function expense_gl_test_authorized(target_company uuid) returns boolean
            language sql stable security definer set search_path=pg_catalog,public,pg_temp as $$
                select target_company=public.tenali_current_company()
                    and exists(select 1 from public.expense_gl_test_allowlist where company_id=target_company)
            $$;
        revoke all on function expense_gl_test_authorized(uuid) from public;
        grant execute on function expense_gl_test_authorized(uuid) to tenali_runtime;

        create table expense_gl_category_reviews (
            id uuid primary key default gen_random_uuid(),
            company_id uuid not null references companies(id),
            category text not null check(category=btrim(category) and length(category) between 1 and 120),
            ledger_account_id uuid not null,
            reviewed_by uuid not null references tenant_users(id),
            notes text not null check(length(btrim(notes)) between 1 and 1000),
            created_at timestamptz not null default now(),
            unique(company_id,id),
            foreign key(company_id,ledger_account_id) references gl_accounts(company_id,id)
        );
        create table expense_gl_category_approvals (
            company_id uuid not null references companies(id),
            category text not null,
            ledger_account_id uuid not null,
            review_id uuid not null,
            approved_by uuid not null references tenant_users(id),
            created_at timestamptz not null default now(),
            primary key(company_id,category),
            unique(company_id,ledger_account_id),
            unique(company_id,review_id),
            foreign key(company_id,review_id) references expense_gl_category_reviews(company_id,id),
            foreign key(company_id,ledger_account_id) references gl_accounts(company_id,id)
        );
        create table expense_gl_draft_reviews (
            id uuid primary key default gen_random_uuid(),
            company_id uuid not null references companies(id),
            category text not null,
            account_id uuid not null,
            amount numeric(14,2) not null check(amount>0),
            expense_date date not null,
            description text not null check(length(btrim(description)) between 1 and 500),
            zero_tax_confirmation text not null check(zero_tax_confirmation='ZERO TAX'),
            request_key text not null check(request_key=btrim(request_key) and length(request_key) between 8 and 120),
            request_hash text not null check(request_hash ~ '^[0-9a-f]{64}$'),
            reviewed_by uuid not null references tenant_users(id),
            created_at timestamptz not null default now(),
            unique(company_id,request_key),
            foreign key(company_id,category) references expense_gl_category_approvals(company_id,category)
        );
        alter table expense_gl_category_reviews enable row level security;
        alter table expense_gl_category_approvals enable row level security;
        alter table expense_gl_draft_reviews enable row level security;
        create policy expense_review_scope on expense_gl_category_reviews to tenali_runtime
            using (company_id=tenali_current_company() and borrowing_gl_review_authorized(
                company_id,nullif(current_setting('app.actor_user_id',true),'')::uuid))
            with check (company_id=tenali_current_company() and borrowing_gl_review_authorized(
                company_id,nullif(current_setting('app.actor_user_id',true),'')::uuid));
        create policy expense_approval_scope on expense_gl_category_approvals to tenali_runtime
            using (company_id=tenali_current_company() and borrowing_gl_review_authorized(
                company_id,nullif(current_setting('app.actor_user_id',true),'')::uuid))
            with check (company_id=tenali_current_company() and borrowing_gl_review_authorized(
                company_id,nullif(current_setting('app.actor_user_id',true),'')::uuid));
        create policy expense_draft_scope on expense_gl_draft_reviews to tenali_runtime
            using (company_id=tenali_current_company() and borrowing_gl_review_authorized(
                company_id,nullif(current_setting('app.actor_user_id',true),'')::uuid))
            with check (company_id=tenali_current_company() and borrowing_gl_review_authorized(
                company_id,nullif(current_setting('app.actor_user_id',true),'')::uuid));
        grant select,insert on expense_gl_category_reviews,expense_gl_category_approvals,
            expense_gl_draft_reviews to tenali_runtime;

        create function expense_gl_review_guard() returns trigger language plpgsql
            security definer set search_path=pg_catalog,public,pg_temp as $$
        declare actor uuid; ledger uuid;
        begin
            if TG_OP <> 'INSERT' then
                raise exception 'Expense GL reviews are immutable' using errcode='23514';
            end if;
            actor := case when TG_TABLE_NAME='expense_gl_category_approvals'
                then (to_jsonb(NEW)->>'approved_by')::uuid else (to_jsonb(NEW)->>'reviewed_by')::uuid end;
            if public.borrowing_gl_review_authorized(NEW.company_id,actor) is distinct from true then
                raise exception 'Expense review requires the current tenant owner or administrator' using errcode='23514';
            end if;
            if current_setting('transaction_isolation') <> 'read committed' then
                raise exception 'Expense review requires read committed isolation' using errcode='23514';
            end if;
            perform pg_advisory_xact_lock(hashtextextended('gl-period:' || NEW.company_id::text,0));
            perform 1 from public.companies where id=NEW.company_id for share;
            perform 1 from public.expense_gl_test_allowlist where company_id=NEW.company_id for share;
            if not found then
                raise exception 'Expense review tenant is not database-allowlisted for testing' using errcode='23514';
            end if;
            if TG_TABLE_NAME='expense_gl_category_reviews' then
                ledger := (to_jsonb(NEW)->>'ledger_account_id')::uuid;
            elsif TG_TABLE_NAME='expense_gl_category_approvals' then
                select r.ledger_account_id into ledger from public.expense_gl_category_reviews r
                    where r.company_id=NEW.company_id and r.id=(to_jsonb(NEW)->>'review_id')::uuid
                      and r.category=NEW.category
                      and r.ledger_account_id=(to_jsonb(NEW)->>'ledger_account_id')::uuid;
            else
                select a.ledger_account_id into ledger from public.expense_gl_category_approvals a
                    where a.company_id=NEW.company_id and a.category=NEW.category;
                if not exists(
                    select 1 from public.cash_gl_mappings m join public.accounts a
                        on a.company_id=m.company_id and a.id=m.account_id
                    join public.gl_accounts g on g.company_id=m.company_id and g.id=m.ledger_account_id
                    join public.companies c on c.id=m.company_id
                    where m.company_id=NEW.company_id and m.account_id=(to_jsonb(NEW)->>'account_id')::uuid
                      and c.cash_gl_active and a.is_active and a.account_type in ('cash','bank')
                      and a.party_id is null and a.opening_balance=0 and g.is_active and g.account_type='asset'
                ) then raise exception 'Draft needs an active explicitly mapped cash/bank account' using errcode='23514'; end if;
            end if;
            if ledger is null or not exists(select 1 from public.gl_accounts
                where company_id=NEW.company_id and id=ledger and is_active and account_type='expense')
               or exists(select 1 from public.gl_lines l join public.gl_vouchers v
                    on v.company_id=l.company_id and v.id=l.voucher_id
                    where l.company_id=NEW.company_id and l.account_id=ledger and v.posted) then
                raise exception 'Review needs a current unused tenant expense ledger' using errcode='23514';
            end if;
            NEW.created_at := clock_timestamp();
            return NEW;
        end $$;
        create trigger expense_review_guard before insert or update or delete on expense_gl_category_reviews
            for each row execute function expense_gl_review_guard();
        create trigger expense_review_guard before insert or update or delete on expense_gl_category_approvals
            for each row execute function expense_gl_review_guard();
        create trigger expense_review_guard before insert or update or delete on expense_gl_draft_reviews
            for each row execute function expense_gl_review_guard();
    """)


def downgrade():
    raise NotImplementedError("Expense review and approval history must be preserved")
