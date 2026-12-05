"""Non-posting borrowing voucher planner. No tenant activation is available."""
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from uuid import UUID

from app.schemas.general_ledger import VoucherCreate
from app.services.manual_cash_posting_plan import LedgerAccount, MappedAccount, plan_manual_cash_voucher


@dataclass(frozen=True)
class PartyLedgerSelection:
    company_id: UUID
    party_id: UUID
    side: str
    ledger: LedgerAccount


def plan_borrowing_voucher(
    *,
    company_id: UUID,
    party_id: UUID,
    source_id: UUID,
    direction: str,
    voucher_date: date,
    description: str,
    amount: Decimal,
    cash_account: MappedAccount,
    selection: PartyLedgerSelection,
) -> VoucherCreate:
    """Plan only; caller must independently verify a current approved mapping.

    This does not read a review, enforce a cap, post a voucher or link a source.
    """
    sides = {"borrow": "liability", "repay": "liability", "lend": "asset", "collect": "asset"}
    expected = sides.get(direction)
    if expected is None:
        raise ValueError("Direction must be borrow, repay, lend or collect")
    if not isinstance(selection, PartyLedgerSelection):
        raise ValueError("An explicit party ledger selection is required")
    if selection.company_id != company_id or selection.party_id != party_id:
        raise ValueError("Party ledger selection must match the company and party")
    if selection.side != expected or selection.ledger.account_type != expected:
        raise ValueError(f"{direction} requires an explicitly selected {expected} ledger")
    inflow = direction in {"borrow", "collect"}
    return plan_manual_cash_voucher(
        company_id=company_id, source_id=source_id, voucher_date=voucher_date,
        description=description, amount=amount,
        from_account=None if inflow else cash_account,
        to_account=cash_account if inflow else None,
        counterpart=selection.ledger,
    )
