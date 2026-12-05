"""Allow new, unused lender/borrower and cash/bank mappings after borrowing GL activation.

Existing mappings, mapped accounts, ledgers and parties remain frozen; only additive mappings for
parties with no borrowings and accounts/ledgers with no activity are accepted.
"""

from alembic import op

revision = "116_additive_borrowing_maps"
down_revision = "115_pool_opening_writeoff"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        create or replace function borrowing_gl_mapping_guard() returns trigger language plpgsql
            security definer set search_path=pg_catalog,public,pg_temp as $$
        declare r public.borrowing_gl_reviews%rowtype;
        begin
            if TG_OP <> 'INSERT' then raise exception 'Borrowing GL mappings are immutable' using errcode='23514'; end if;
            if public.borrowing_gl_review_authorized(NEW.company_id,NEW.approved_by) is distinct from true then
                raise exception 'Borrowing GL mapping requires the current tenant owner or administrator' using errcode='23514';
            end if;
            perform pg_advisory_xact_lock(hashtextextended('gl-period:' || NEW.company_id::text,0));
            perform 1 from public.companies where id=NEW.company_id for update;
            select * into r from public.borrowing_gl_reviews where id=NEW.review_id and company_id=NEW.company_id;
            if not found or r.party_id<>NEW.party_id or r.side<>NEW.side
               or r.ledger_account_id<>NEW.ledger_account_id or r.state<>'review_only'
               or not exists(select 1 from public.parties p where p.id=NEW.party_id and p.company_id=NEW.company_id and p.is_active)
               or not exists(select 1 from public.gl_accounts a where a.id=NEW.ledger_account_id
                   and a.company_id=NEW.company_id and a.is_active and a.account_type=NEW.side)
               or exists(select 1 from public.cash_gl_mappings m where m.company_id=NEW.company_id
                   and m.ledger_account_id=NEW.ledger_account_id)
               or exists(select 1 from public.borrowings b where b.company_id=NEW.company_id and b.party_id=NEW.party_id)
               or exists(select 1 from public.gl_lines l join public.gl_vouchers v
                   on v.company_id=l.company_id and v.id=l.voucher_id
                   where l.company_id=NEW.company_id and l.account_id=NEW.ledger_account_id and v.posted) then
                raise exception 'Borrowing mapping requires an explicit current review and unused tenant party ledger' using errcode='23514';
            end if;
            NEW.created_at := clock_timestamp();
            return NEW;
        end $$;

        create or replace function borrowing_gl_freeze_cash_mapping() returns trigger language plpgsql
            security definer set search_path=pg_catalog,public,pg_temp as $$
        declare c uuid; enabled boolean;
        begin
            if TG_OP='UPDATE' and NEW.company_id is distinct from OLD.company_id then
                raise exception 'Cash mapping tenant cannot change' using errcode='23514';
            end if;
            c := case when TG_OP='DELETE' then OLD.company_id else NEW.company_id end;
            perform pg_advisory_xact_lock(hashtextextended('gl-period:' || c::text,0));
            select borrowing_gl_active into enabled from public.companies where id=c for share;
            if coalesce(enabled,false) then
                if TG_OP<>'INSERT' then
                    raise exception 'Cash mappings are frozen while borrowing GL is active' using errcode='23514';
                end if;
                if not exists(select 1 from public.accounts a where a.company_id=c and a.id=NEW.account_id
                        and a.is_active and a.party_id is null and a.account_type in ('cash','bank')
                        and a.opening_balance=0)
                   or not exists(select 1 from public.gl_accounts g where g.company_id=c and g.id=NEW.ledger_account_id
                        and g.is_active and g.account_type='asset')
                   or exists(select 1 from public.account_transactions t where t.company_id=c
                        and (t.from_account_id=NEW.account_id or t.to_account_id=NEW.account_id))
                   or exists(select 1 from public.borrowing_gl_mappings m where m.company_id=c
                        and m.ledger_account_id=NEW.ledger_account_id)
                   or exists(select 1 from public.gl_lines l join public.gl_vouchers v
                        on v.company_id=l.company_id and v.id=l.voucher_id
                        where l.company_id=c and l.account_id=NEW.ledger_account_id and v.posted) then
                    raise exception 'New cash mappings after borrowing activation need an unused account and ledger' using errcode='23514';
                end if;
            end if;
            if TG_OP='DELETE' then return OLD; end if;
            return NEW;
        end $$;
    """)


def downgrade():
    raise NotImplementedError("Borrowing GL mapping guards must not be loosened or restored implicitly")
