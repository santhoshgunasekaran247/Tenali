"""Link explicitly reviewed zero-tax expenses to cash and ledger postings."""
from alembic import op

revision = "081_expense_gl_posting"
down_revision = "080_expense_gl_review"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        lock table expense_gl_category_approvals, purchase_gl_policies, gl_vouchers, gl_lines in share row exclusive mode;
        do $$ begin
            if exists(
                select 1 from expense_gl_category_approvals a join purchase_gl_policies p
                  on p.company_id=a.company_id and p.expense_account_id=a.ledger_account_id
                where p.active
            ) then
                raise exception 'An approved expense ledger conflicts with an active purchase policy; reconcile before upgrading'
                    using errcode='23514';
            end if;
            if exists(
                select 1 from expense_gl_category_approvals a
                join gl_lines l on l.company_id=a.company_id and l.account_id=a.ledger_account_id
                join gl_vouchers v on v.company_id=l.company_id and v.id=l.voucher_id
                where v.posted
            ) then
                raise exception 'Cannot reserve an approved expense ledger with existing posted activity; reconcile before upgrading'
                    using errcode='23514';
            end if;
        end $$;

        create table expense_gl_postings (
            company_id uuid not null references companies(id),
            draft_id uuid not null references expense_gl_draft_reviews(id),
            transaction_id uuid not null references account_transactions(id),
            posted_by uuid not null references tenant_users(id),
            created_at timestamptz not null default now(),
            primary key(company_id,draft_id),
            unique(company_id,transaction_id)
        );
        alter table expense_gl_postings enable row level security;
        create policy expense_posting_scope on expense_gl_postings to tenali_runtime
            using (company_id=tenali_current_company() and borrowing_gl_review_authorized(
                company_id,nullif(current_setting('app.actor_user_id',true),'')::uuid))
            with check (company_id=tenali_current_company() and borrowing_gl_review_authorized(
                company_id,nullif(current_setting('app.actor_user_id',true),'')::uuid));
        grant select,insert on expense_gl_postings to tenali_runtime;

        create function expense_gl_posting_guard() returns trigger language plpgsql
            security definer set search_path=pg_catalog,public,pg_temp as $$
        begin
            if TG_OP <> 'INSERT' then
                raise exception 'Expense postings are immutable; reverse the cash transaction' using errcode='23514';
            end if;
            if current_setting('transaction_isolation') <> 'read committed'
               or public.borrowing_gl_review_authorized(NEW.company_id,NEW.posted_by) is distinct from true then
                raise exception 'Expense posting requires a tenant owner or administrator and read committed isolation'
                    using errcode='23514';
            end if;
            perform pg_advisory_xact_lock(hashtextextended('gl-period:' || NEW.company_id::text,0));
            perform 1 from public.expense_gl_test_allowlist where company_id=NEW.company_id for share;
            if not found then
                raise exception 'Expense posting requires a database-allowlisted test tenant' using errcode='23514';
            end if;
            NEW.created_at := clock_timestamp();
            return NEW;
        end $$;
        create trigger expense_gl_posting_guard before insert or update or delete on expense_gl_postings
            for each row execute function expense_gl_posting_guard();

        create function expense_gl_verify_posting() returns trigger language plpgsql
            security definer set search_path=pg_catalog,public,pg_temp as $$
        declare tenant uuid; transaction_id uuid; tx public.account_transactions%rowtype;
        begin
            tenant := NEW.company_id;
            if TG_TABLE_NAME='account_transactions' then
                if NEW.category is distinct from 'business_expense' or NEW.reversal_of_transaction_id is not null then
                    return null;
                end if;
                transaction_id := NEW.id;
            else
                transaction_id := NEW.transaction_id;
            end if;
            select * into tx from public.account_transactions
                where company_id=tenant and id=transaction_id;
            if not found then
                raise exception 'Expense posting requires a tenant cash transaction' using errcode='23514';
            end if;
            if not exists(select 1 from public.companies where id=tenant and cash_gl_active) then
                if TG_TABLE_NAME='expense_gl_postings' then
                    raise exception 'Expense posting requires active cash GL' using errcode='23514';
                end if;
                return null;
            end if;
            if not exists(
                select 1 from public.expense_gl_postings p
                join public.expense_gl_draft_reviews d on d.id=p.draft_id and d.company_id=p.company_id
                join public.expense_gl_category_approvals a on a.company_id=d.company_id and a.category=d.category
                join public.gl_accounts g on g.company_id=a.company_id and g.id=a.ledger_account_id
                join public.cash_gl_mappings m on m.company_id=d.company_id and m.account_id=d.account_id
                join public.accounts cash on cash.company_id=m.company_id and cash.id=m.account_id
                join public.gl_vouchers v on v.company_id=tx.company_id and v.id=tx.cash_gl_voucher_id
                join public.gl_lines l on l.company_id=v.company_id and l.voucher_id=v.id and l.account_id=g.id
                where p.company_id=tenant and p.transaction_id=tx.id
                  and tx.category='business_expense' and tx.source_type is null and tx.source_id is null
                  and tx.reversal_of_transaction_id is null and tx.from_account_id=d.account_id
                  and tx.to_account_id is null and tx.amount=d.amount and tx.transaction_date=d.expense_date
                  and tx.description=d.description and tx.payment_mode is null and tx.reference is null
                  and d.zero_tax_confirmation='ZERO TAX'
                  and cash.is_active and cash.is_company_account and cash.party_id is null
                  and cash.account_type in ('cash','bank') and cash.opening_balance=0
                  and g.is_active and g.account_type='expense' and v.posted
                  and v.source_type='account_transaction' and v.source_id=tx.id::text
                  and v.voucher_date=tx.transaction_date and v.reversal_of is null
                  and l.debit=tx.amount and l.credit=0
            ) then
                raise exception 'Expense requires its reviewed draft, approved ledger and exact linked cash voucher'
                    using errcode='23514';
            end if;
            return null;
        end $$;
        create constraint trigger expense_gl_verify_transaction after insert or update on account_transactions
            deferrable initially deferred for each row execute function expense_gl_verify_posting();
        create constraint trigger expense_gl_verify_posting after insert on expense_gl_postings
            deferrable initially deferred for each row execute function expense_gl_verify_posting();

        create function expense_gl_ledger_reserved(target_company uuid, target_ledger uuid) returns boolean
            language sql stable security definer set search_path=pg_catalog,public,pg_temp as $$
                select target_company=public.tenali_current_company()
                    and exists(select 1 from public.expense_gl_category_approvals
                               where company_id=target_company and ledger_account_id=target_ledger)
            $$;
        revoke all on function expense_gl_ledger_reserved(uuid,uuid) from public;
        grant execute on function expense_gl_ledger_reserved(uuid,uuid) to tenali_runtime;

        create function expense_gl_verify_reserved_voucher() returns trigger language plpgsql
            security definer set search_path=pg_catalog,public,pg_temp as $$
        begin
            if not NEW.posted or OLD.posted then return null; end if;
            if exists(
                select 1 from public.gl_lines l
                join public.expense_gl_category_approvals a
                  on a.company_id=l.company_id and a.ledger_account_id=l.account_id
                where l.company_id=NEW.company_id and l.voucher_id=NEW.id
                  and not exists(
                      select 1 from public.account_transactions t
                      join public.expense_gl_postings p on p.company_id=t.company_id
                        and p.transaction_id=coalesce(t.reversal_of_transaction_id,t.id)
                      join public.expense_gl_draft_reviews d
                        on d.company_id=p.company_id and d.id=p.draft_id and d.category=a.category
                      where t.company_id=NEW.company_id and t.cash_gl_voucher_id=NEW.id
                        and NEW.source_type='account_transaction' and NEW.source_id=t.id::text
                  )
            ) then
                raise exception 'Approved expense ledgers require linked reviewed expense postings'
                    using errcode='23514';
            end if;
            return null;
        end $$;
        create constraint trigger expense_gl_reserved_voucher after update of posted on gl_vouchers
            deferrable initially deferred for each row execute function expense_gl_verify_reserved_voucher();

        create function expense_gl_lock_voucher_accounts() returns trigger language plpgsql
            security definer set search_path=pg_catalog,public,pg_temp as $$
        begin
            if NEW.posted and not OLD.posted and current_setting('transaction_isolation') <> 'read committed' then
                perform 1 from public.gl_accounts a join public.gl_lines l
                    on l.company_id=a.company_id and l.account_id=a.id
                    where l.company_id=NEW.company_id and l.voucher_id=NEW.id
                    order by a.id for share of a;
            end if;
            return NEW;
        end $$;
        create trigger expense_gl_lock_voucher_accounts before update of posted on gl_vouchers
            for each row execute function expense_gl_lock_voucher_accounts();

        create function expense_gl_purchase_policy_guard() returns trigger language plpgsql
            security definer set search_path=pg_catalog,public,pg_temp as $$
        begin
            if NEW.active then
                if current_setting('transaction_isolation') <> 'read committed' then
                    raise exception 'Purchase policy activation requires read committed isolation' using errcode='23514';
                end if;
                perform pg_advisory_xact_lock(hashtextextended('gl-period:' || NEW.company_id::text,0));
                if exists(select 1 from public.expense_gl_category_approvals
                          where company_id=NEW.company_id and ledger_account_id=NEW.expense_account_id) then
                    raise exception 'Purchase policy expense ledger is reserved for reviewed expenses' using errcode='23514';
                end if;
            end if;
            return NEW;
        end $$;
        create trigger expense_gl_purchase_policy_guard before insert or update on purchase_gl_policies
            for each row execute function expense_gl_purchase_policy_guard();

        create or replace function expense_gl_review_guard() returns trigger language plpgsql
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
               or (TG_TABLE_NAME<>'expense_gl_draft_reviews' and exists(
                    select 1 from public.gl_lines l join public.gl_vouchers v
                    on v.company_id=l.company_id and v.id=l.voucher_id
                    where l.company_id=NEW.company_id and l.account_id=ledger and v.posted)) then
                raise exception 'Review needs a current tenant expense ledger; new approvals must be unused' using errcode='23514';
            end if;
            if exists(select 1 from public.purchase_gl_policies
                      where company_id=NEW.company_id and expense_account_id=ledger and active) then
                raise exception 'Expense ledger is assigned to an active purchase policy' using errcode='23514';
            end if;
            if TG_TABLE_NAME='expense_gl_category_approvals' then
                -- A stale snapshot must not post to a ledger reserved after that snapshot.
                update public.gl_accounts set name=name where company_id=NEW.company_id and id=ledger;
            end if;
            NEW.created_at := clock_timestamp();
            return NEW;
        end $$;
    """)


def downgrade():
    raise NotImplementedError("Expense posting links and reversals must be preserved")
