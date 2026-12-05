"""UPI money goes straight into the business bank account.

A shop's UPI QR pays into the business bank account, but sales paid by UPI were kept in a separate "<store> UPI"
bank ledger that no bank statement ever matches. ``accounts.deposits_into_account_id`` lets a UPI account name the
bank account its money really lands in; sales and refunds by UPI then post to that bank account directly.

* Only UPI accounts may point somewhere, only to an active business bank (or other non-cash, non-card, non-UPI)
  account of the same company, and never to themselves.
* Where a business has exactly one such bank account, its existing UPI accounts are pointed at it. Money already
  sitting in the old UPI ledgers stays there until it is moved with "Card / UPI money to receive".
"""
from alembic import op

revision = "129_upi_deposits_into_bank"
down_revision = "128_purchase_dates_stock_cost"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        alter table accounts add column if not exists deposits_into_account_id uuid references accounts(id);
        alter table accounts add constraint accounts_deposits_into_upi_only
            check (deposits_into_account_id is null
                   or (payment_channel = 'upi' and deposits_into_account_id <> id));

        create or replace function money_account_deposit_guard() returns trigger language plpgsql as $$
        begin
            if NEW.deposits_into_account_id is not null and not exists(
                select 1 from accounts b where b.company_id=NEW.company_id and b.id=NEW.deposits_into_account_id
                  and b.is_active and b.party_id is null and b.payment_channel in ('bank','other')) then
                raise exception 'UPI money can only go into an active bank account of this business'
                    using errcode='23514';
            end if;
            return NEW;
        end $$;
        create trigger money_account_deposit_guard before insert or update of deposits_into_account_id on accounts
            for each row execute function money_account_deposit_guard();

        update accounts u set deposits_into_account_id = b.id
        from (select company_id, (array_agg(id))[1] as id from accounts
              where is_active and party_id is null and payment_channel='bank'
              group by company_id having count(*)=1) b
        where u.company_id=b.company_id and u.payment_channel='upi' and u.is_active and u.party_id is null
          and u.deposits_into_account_id is null;
    """)


def downgrade() -> None:
    op.execute("""
        drop trigger if exists money_account_deposit_guard on accounts;
        drop function if exists money_account_deposit_guard();
        alter table accounts drop constraint if exists accounts_deposits_into_upi_only;
        alter table accounts drop column if exists deposits_into_account_id;
    """)
