"""Pick the money account a sale's payment goes into from the payment method chosen at the counter."""

from __future__ import annotations

from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import text

MODE_CHANNELS = {
    "cash": "cash", "upi": "upi", "card": "card",
    "bank": "bank", "bank_transfer": "bank", "neft": "bank", "rtgs": "bank", "imps": "bank", "cheque": "bank",
}
LABELS = {"cash": "cash drawer", "upi": "UPI", "card": "card machine", "bank": "bank account"}


def channel_for(payment_mode: str | None) -> str | None:
    return MODE_CHANNELS.get((payment_mode or "").strip().lower())


def resolve_payment_account(db, company_id: str, store_id: str | None, payment_mode: str | None) -> str:
    """The store's own account for the channel, else a company-level one. Raises a plain-English 422 if none exist."""
    channel = channel_for(payment_mode)
    if not channel:
        raise HTTPException(422, "Choose how the customer paid: cash, UPI, card or bank transfer")
    # A UPI account that names the bank its QR pays into sends the money straight to that bank account.
    row = db.execute(text("""select coalesce(d.id, a.id) from accounts a
        left join accounts d on d.company_id=a.company_id and d.is_active and d.party_id is null
          and d.id=nullif(to_jsonb(a)->>'deposits_into_account_id','')::uuid
        where a.company_id=:company and a.is_active and a.party_id is null
          and coalesce(to_jsonb(a)->>'payment_channel', a.account_type)=:channel
          and (a.store_id is null or a.store_id=cast(:store as uuid))
        order by (a.store_id is null), a.created_at limit 1"""),
        {"company": company_id, "channel": channel, "store": str(store_id) if store_id else None}).first()
    if not row:
        raise HTTPException(422, f"This store has no {LABELS[channel]} account yet. Add one in Stores or in "
                                 "Bank Accounts Setup, then try again.")
    return str(row[0])


COLLECTION_ONLY = {"card": "a card machine account that only collects customer payments",
                   "upi": "a UPI account that only collects customer payments"}


def deposit_account(db, company_id: str, account_id) -> str | None:
    """The account money received into ``account_id`` really lands in: a UPI account's linked bank, else itself."""
    if not account_id:
        return None
    target = db.execute(text("""select d.id from accounts a join accounts d on d.company_id=a.company_id
            and d.id=nullif(to_jsonb(a)->>'deposits_into_account_id','')::uuid and d.is_active and d.party_id is null
        where a.company_id=:company and a.id=cast(:account as uuid)"""),
        {"company": company_id, "account": str(account_id)}).scalar()
    return str(target) if isinstance(target, (str, UUID)) else str(account_id)


def link_upi_to_only_bank(db, company_id: str, upi_account_id: str | None = None) -> None:
    """When the business has exactly one bank account, UPI accounts not yet linked pay straight into it."""
    if not db.execute(text("""select exists(select 1 from information_schema.columns where table_schema='public'
            and table_name='accounts' and column_name='deposits_into_account_id')""")).scalar_one():
        return
    db.execute(text("""update accounts u set deposits_into_account_id=b.id
        from (select (array_agg(id))[1] as id from accounts where company_id=:company and is_active
              and party_id is null and payment_channel='bank' having count(*)=1) b
        where u.company_id=:company and u.payment_channel='upi' and u.is_active and u.party_id is null
          and u.deposits_into_account_id is null and (cast(:account as uuid) is null or u.id=cast(:account as uuid))"""),
        {"company": company_id, "account": upi_account_id})


def assert_pay_out_account(db, company_id: str, account_id) -> None:
    """Money paid to suppliers or for expenses leaves from cash or a bank account, never from a collection account."""
    channel = db.execute(text("""select coalesce(to_jsonb(a)->>'payment_channel', a.account_type) from accounts a
        where a.company_id=:company and a.id=cast(:account as uuid) and a.party_id is null"""),
        {"company": company_id, "account": str(account_id)}).scalar()
    if channel in COLLECTION_ONLY:
        raise HTTPException(422, f"You chose {COLLECTION_ONLY[channel]}. Pay from your bank account (for UPI, "
                                 "bank transfer, cheque or debit card) or from cash.")
