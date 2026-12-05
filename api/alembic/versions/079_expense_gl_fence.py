"""Fence unsupported legacy expenses; do not activate expense GL posting."""
from alembic import op

revision = "079_expense_gl_fence"
down_revision = "078_borrowing_gl_posting"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        create function expense_cash_gl_fence() returns trigger language plpgsql
            security definer set search_path=pg_catalog,public,pg_temp as $$
        declare c uuid; enabled boolean;
        begin
            for c in
                select distinct x.company_id from
                    (select case when TG_OP <> 'INSERT' then OLD.company_id end as company_id
                     union all
                     select case when TG_OP <> 'DELETE' then NEW.company_id end) x
                where x.company_id is not null order by x.company_id
            loop
                select cash_gl_active into enabled from public.companies where id=c for share;
                if coalesce(enabled,false) then
                    raise exception 'Legacy expenses are unsupported while cash ledger is active'
                        using errcode='23514';
                end if;
            end loop;
            if TG_OP='DELETE' then return OLD; end if;
            return NEW;
        end $$;
        create trigger expense_cash_gl_fence before insert or update or delete on expenses
            for each row execute function expense_cash_gl_fence();

        create function expense_cash_gl_activation_fence() returns trigger language plpgsql
            security definer set search_path=pg_catalog,public,pg_temp as $$
        begin
            if not OLD.cash_gl_active and NEW.cash_gl_active then
                if current_setting('transaction_isolation') <> 'read committed' then
                    raise exception 'Cash GL activation requires read committed isolation'
                        using errcode='23514';
                end if;
                if exists(select 1 from public.expenses where company_id=NEW.id)
                   or exists(select 1 from public.deleted_records
                             where company_id=NEW.id and entity_type='expenses') then
                    raise exception 'Cash GL activation requires no expense history'
                        using errcode='23514';
                end if;
            end if;
            return NEW;
        end $$;
        create trigger expense_cash_gl_activation_fence before update of cash_gl_active on companies
            for each row execute function expense_cash_gl_activation_fence();
    """)


def downgrade():
    raise NotImplementedError("The expense cash-ledger safety fence must be preserved")
