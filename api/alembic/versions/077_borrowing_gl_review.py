"""Record non-activating reviews of proposed borrowing ledger accounts."""
from alembic import op

revision = "077_borrowing_gl_review"
down_revision = "076_inventory_transfer_review"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        create table borrowing_gl_reviews (
            id uuid primary key default gen_random_uuid(),
            company_id uuid not null references companies(id),
            party_id uuid not null references parties(id),
            ledger_account_id uuid not null,
            side text not null check(side in ('asset','liability')),
            reviewed_by uuid not null references tenant_users(id),
            notes text not null check(length(trim(notes)) between 1 and 1000),
            state text not null default 'review_only' check(state='review_only'),
            created_at timestamptz not null default now(),
            foreign key(company_id,ledger_account_id) references gl_accounts(company_id,id)
        );
        create index borrowing_gl_reviews_company on borrowing_gl_reviews(company_id,created_at,id);

        create function borrowing_gl_review_authorized(target_company uuid, target_user uuid)
        returns boolean language sql stable security definer set search_path=public,pg_temp as $$
            select target_company=tenali_current_company()
               and target_user=nullif(current_setting('app.actor_user_id',true),'')::uuid
               and exists(select 1 from tenant_memberships m join tenant_users u on u.id=m.user_id
                   where m.company_id=target_company and m.user_id=target_user
                     and m.is_active and u.is_active and m.role in ('owner','admin'))
        $$;
        revoke all on function borrowing_gl_review_authorized(uuid,uuid) from public;
        grant execute on function borrowing_gl_review_authorized(uuid,uuid) to tenali_runtime;

        create function borrowing_gl_review_guard() returns trigger language plpgsql as $$
        begin
            if TG_OP <> 'INSERT' then
                raise exception 'Borrowing ledger reviews are immutable' using errcode='23514';
            end if;
            if NEW.state <> 'review_only' then
                raise exception 'Borrowing ledger activation is unavailable' using errcode='23514';
            end if;
            if borrowing_gl_review_authorized(NEW.company_id,NEW.reviewed_by) is distinct from true then
                raise exception 'Borrowing ledger review requires the current tenant owner or administrator'
                    using errcode='23514';
            end if;
            perform pg_advisory_xact_lock(hashtextextended('gl-period:' || NEW.company_id::text,0));
            if not exists(select 1 from parties where id=NEW.party_id
                          and company_id=NEW.company_id and is_active) then
                raise exception 'Select an active party in this tenant' using errcode='23514';
            end if;
            if not exists(select 1 from gl_accounts where id=NEW.ledger_account_id
                          and company_id=NEW.company_id and is_active and account_type=NEW.side) then
                raise exception 'Select an active tenant ledger matching the selected side' using errcode='23514';
            end if;
            if exists(select 1 from cash_gl_mappings
                      where company_id=NEW.company_id and ledger_account_id=NEW.ledger_account_id) then
                raise exception 'A cash ledger cannot be reviewed as a party ledger' using errcode='23514';
            end if;
            if exists(select 1 from borrowings where company_id=NEW.company_id and party_id=NEW.party_id)
               or exists(select 1 from gl_lines l join gl_vouchers v
                         on v.company_id=l.company_id and v.id=l.voucher_id
                         where l.company_id=NEW.company_id and l.account_id=NEW.ledger_account_id
                           and v.posted) then
                raise exception 'Existing party or ledger activity requires a separate opening reconciliation'
                    using errcode='23514';
            end if;
            NEW.created_at := clock_timestamp();
            return NEW;
        end $$;
        create trigger borrowing_gl_review_guard before insert or update or delete
            on borrowing_gl_reviews for each row execute function borrowing_gl_review_guard();
        alter table borrowing_gl_reviews enable row level security;
        create policy borrowing_gl_review_scope on borrowing_gl_reviews to tenali_runtime
            using (company_id=tenali_current_company() and borrowing_gl_review_authorized(
                company_id,nullif(current_setting('app.actor_user_id',true),'')::uuid))
            with check (company_id=tenali_current_company() and borrowing_gl_review_authorized(
                company_id,nullif(current_setting('app.actor_user_id',true),'')::uuid));
        grant select,insert on borrowing_gl_reviews to tenali_runtime;
    """)


def downgrade():
    raise NotImplementedError("Borrowing ledger reviews must not be discarded by downgrade")
