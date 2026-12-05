"""Classify money accounts by payment channel and store, and link each one to its own ledger.

* ``accounts.payment_channel`` records what the account really is (cash drawer, UPI, card machine, bank or
  other). ``account_type`` stays the settlement class used by every posting guard: cash, or bank for
  everything that settles through a bank (UPI, card, other). Inserts or updates that still send ``upi``,
  ``card`` or ``other`` as the account type are normalised by a trigger, so older callers keep working.
* ``link_money_account_ledger`` creates a ledger in the right group (cash in hand, bank accounts, or a
  "card payments to be received" current asset for card machines) and maps the account to it. It only links
  unused, zero-opening, non-party accounts, matching the existing cash-mapping guards.
* Existing eligible accounts of tenants that already use cash ledger posting are linked here.
* ``products.inventory_purpose`` separates stock kept for sale from items the business keeps for its own use.
  Own-use items can never be listed on the storefront.
"""

from alembic import op

revision = "121_money_account_classification"
down_revision = "120_product_sale_returns"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        alter table accounts add column if not exists payment_channel text;
        update accounts set payment_channel = case when account_type in ('cash','upi','card','bank') then account_type
                                                   else 'other' end
            where payment_channel is null;
        update accounts a set account_type = 'bank'
            where a.account_type not in ('cash','bank')
              and not exists(select 1 from cash_gl_mappings m where m.company_id=a.company_id and m.account_id=a.id);
        alter table accounts alter column payment_channel set not null;
        alter table accounts add constraint accounts_payment_channel_check
            check (payment_channel in ('cash','upi','card','bank','other'));
        alter table accounts add constraint accounts_channel_matches_type
            check (account_type in ('cash','bank') and (payment_channel = 'cash') = (account_type = 'cash'));

        create function money_account_normalise() returns trigger language plpgsql as $$
        begin
            if NEW.account_type in ('upi','card','other') then
                NEW.payment_channel := NEW.account_type;
                NEW.account_type := 'bank';
            elsif TG_OP = 'INSERT' and NEW.payment_channel is null then
                NEW.payment_channel := NEW.account_type;
            elsif NEW.account_type = 'cash' then
                NEW.payment_channel := 'cash';
            elsif NEW.account_type = 'bank' and NEW.payment_channel = 'cash' then
                NEW.payment_channel := 'bank';
            end if;
            return NEW;
        end $$;
        create trigger money_account_normalise before insert or update of account_type, payment_channel on accounts
            for each row execute function money_account_normalise();

        create function link_money_account_ledger(p_company uuid, p_account uuid) returns uuid
            language plpgsql as $$
        declare a record; ledger uuid; grp text; lname text;
        begin
            select ledger_account_id into ledger from cash_gl_mappings
                where company_id=p_company and account_id=p_account;
            if ledger is not null then return ledger; end if;
            select * into a from accounts where company_id=p_company and id=p_account for update;
            if not found or not a.is_active or a.party_id is not null or a.account_type not in ('cash','bank')
               or a.opening_balance <> 0
               or exists(select 1 from account_transactions t where t.company_id=p_company
                         and (t.from_account_id=p_account or t.to_account_id=p_account)) then
                return null;
            end if;
            grp := case a.payment_channel when 'cash' then 'cash_in_hand' when 'card' then 'current_assets'
                                          else 'bank_accounts' end;
            lname := left(a.nickname || case when a.payment_channel='card'
                                             then ' - card payments to be received' else '' end, 160);
            insert into gl_accounts(company_id,code,name,account_type,account_group)
                values(p_company,
                       'ACC-' || upper(a.payment_channel) || '-' || upper(substr(replace(p_account::text,'-',''),1,12)),
                       lname,'asset',grp)
                returning id into ledger;
            insert into cash_gl_mappings(company_id,account_id,ledger_account_id) values(p_company,p_account,ledger);
            return ledger;
        end $$;
        grant execute on function link_money_account_ledger(uuid,uuid) to tenali_runtime;

        do $$
        declare r record;
        begin
            for r in select a.company_id, a.id from accounts a join companies c on c.id=a.company_id
                     where c.cash_gl_active and a.is_active and a.party_id is null
                       and not exists(select 1 from cash_gl_mappings m where m.company_id=a.company_id and m.account_id=a.id)
            loop
                perform link_money_account_ledger(r.company_id, r.id);
            end loop;
        end $$;

        alter table products add column if not exists inventory_purpose text not null default 'for_sale';
        alter table products add constraint products_inventory_purpose_check
            check (inventory_purpose in ('for_sale','own_use'));
        alter table products add constraint products_own_use_not_listed
            check (inventory_purpose = 'for_sale' or not catalog_visible);
    """)


def downgrade():
    op.execute("""
        alter table products drop constraint if exists products_own_use_not_listed;
        alter table products drop constraint if exists products_inventory_purpose_check;
        alter table products drop column if exists inventory_purpose;
        drop function if exists link_money_account_ledger(uuid,uuid);
        drop trigger if exists money_account_normalise on accounts;
        drop function if exists money_account_normalise();
        alter table accounts drop constraint if exists accounts_channel_matches_type;
        update accounts a set account_type = a.payment_channel
            where a.payment_channel in ('upi','card','other')
              and not exists(select 1 from cash_gl_mappings m where m.company_id=a.company_id and m.account_id=a.id);
        alter table accounts drop constraint if exists accounts_payment_channel_check;
        alter table accounts drop column if exists payment_channel;
    """)
