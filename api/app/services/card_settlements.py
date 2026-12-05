"""Card and online-payment settlement: the accounts team moves money the bank has paid out of a store's
"card payments to be received" account into the bank, and books the bank's fee as an expense."""
from __future__ import annotations

from datetime import date
from decimal import Decimal

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.schemas.accounts import AccountTransactionCreate
from app.services import cash_gl
from app.services.access import allowed_stores
from app.services.accounts_service import AccountsService
from app.services.period_lock_service import lock_period_for_write
from app.services.refund_settlements import PENDING_REFUND_SQL

FEE_LEDGER_CODE = "BANK-CHARGES"

# Accounts whose money arrives later: store card machines and any non-cash account set as an online
# store's payment-holding (Razorpay) account. Balances match the account tally as of :as_of.
_PENDING_SQL = f"""
    select a.id, a.nickname, a.store_id, s.name as store_name, a.payment_channel,
           to_jsonb(a)->>'deposits_into_account_id' as deposits_into_account_id,
           a.opening_balance
             + coalesce((select sum(t.amount) from account_transactions t
                         where t.company_id=a.company_id and t.to_account_id=a.id
                           and t.transaction_date<=:as_of and not {PENDING_REFUND_SQL}), 0)
             - coalesce((select sum(t.amount) from account_transactions t
                         where t.company_id=a.company_id and t.from_account_id=a.id
                           and t.transaction_date<=:as_of and not {PENDING_REFUND_SQL}), 0) as to_receive,
           (select max(t.transaction_date) from account_transactions t
             where t.company_id=a.company_id and t.from_account_id=a.id
               and t.category='card_settlement') as last_settled_on
    from accounts a
    left join stores s on s.company_id=a.company_id and s.id=a.store_id
    where a.company_id=:company and a.is_active and a.party_id is null
      and (a.payment_channel in ('card','upi')
           or (a.payment_channel <> 'cash'
               and exists(select 1 from stores o where o.company_id=a.company_id and o.kind='online'
                          and o.settlement_account_id=a.id)))
"""


def _visible(rows, identity) -> list[dict]:
    stores = allowed_stores(identity)
    return [dict(row) for row in rows
            if stores is None or (row["store_id"] is not None and str(row["store_id"]) in stores)]


def _waiting(row) -> bool:
    """UPI accounts that pay straight into the bank only appear while an older balance is still left in them."""
    return not (row["payment_channel"] == "upi" and row["deposits_into_account_id"] and Decimal(row["to_receive"]) == 0)


def pending(db: Session, company_id: str, as_of: date | None = None) -> dict:
    rows = db.execute(text(_PENDING_SQL + " order by s.name nulls last, a.nickname"),
                      {"company": company_id, "as_of": as_of or date.today()}).mappings().all()
    items = [row for row in _visible(rows, db.info.get("tenant_context")) if _waiting(row)]
    return {"items": items, "total_to_receive": sum((Decimal(row["to_receive"]) for row in items), Decimal("0"))}


def _fee_ledger(db: Session, company_id: str) -> str:
    found = db.execute(text("select id from gl_accounts where company_id=:company and code=:code"),
                       {"company": company_id, "code": FEE_LEDGER_CODE}).scalar_one_or_none()
    if found:
        return str(found)
    return str(db.execute(text("""insert into gl_accounts(company_id,code,name,account_type,account_group)
        values(:company,:code,'Bank charges & card fees','expense','indirect_expenses') returning id"""),
        {"company": company_id, "code": FEE_LEDGER_CODE}).scalar_one())


def settle(db: Session, company_id: str, payload) -> dict:
    received = payload.amount_received
    fee = payload.fee
    if received < 0 or fee < 0 or received + fee <= 0:
        raise HTTPException(422, "Enter the amount the bank paid in, the fee it kept, or both")
    when = payload.settlement_date or date.today()
    lock_period_for_write(db, company_id, "Card settlement")
    account = db.execute(text(_PENDING_SQL + " and a.id=:account for update of a"),
                         {"company": company_id, "account": str(payload.card_account_id), "as_of": when}).mappings().first()
    if not account or not _visible([account], db.info.get("tenant_context")):
        raise HTTPException(404, "Choose a card machine, UPI or online-payment account of this business")
    if received + fee > Decimal(account["to_receive"]):
        raise HTTPException(422, f"Only {Decimal(account['to_receive']):.2f} is waiting to be received in "
                                 f"{account['nickname']}; the amount paid in plus the fee cannot be more than that")
    if received > 0:
        bank = db.execute(text("""select payment_channel from accounts where company_id=:company and id=:id
            and is_active and party_id is null"""),
            {"company": company_id, "id": str(payload.bank_account_id) if payload.bank_account_id else None}).scalar()
        if bank not in ("bank", "upi", "other") or str(payload.bank_account_id) == str(payload.card_account_id):
            raise HTTPException(422, "Choose the bank account the money was paid into")
    service = AccountsService(db)
    reference = payload.reference
    transfer = fee_entry = None
    if received > 0:
        transfer = service.create_transaction(company_id, AccountTransactionCreate(
            from_account_id=payload.card_account_id, to_account_id=payload.bank_account_id, amount=received,
            payment_mode="bank_transfer", reference=reference, category="card_settlement",
            description=f"Bank paid out card/online payments from {account['nickname']}",
            transaction_date=when), commit=False)
    if fee > 0:
        counterpart = _fee_ledger(db, company_id) if cash_gl.locked_active(db, company_id) else None
        fee_entry = service.create_transaction(company_id, AccountTransactionCreate(
            from_account_id=payload.card_account_id, amount=fee, counterpart_ledger_account_id=counterpart,
            payment_mode="bank_charges", reference=reference, category="card_fees",
            description=f"Bank fee kept on card/online payments from {account['nickname']}",
            transaction_date=when), commit=False)
    db.commit()
    left = Decimal(account["to_receive"]) - received - fee
    return {"transfer_transaction_id": transfer["id"] if transfer else None,
            "fee_transaction_id": fee_entry["id"] if fee_entry else None,
            "still_to_receive": left}
