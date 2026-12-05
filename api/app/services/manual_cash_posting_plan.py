"""Pure validation and voucher planning; not connected to operational posting."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from uuid import UUID

from app.schemas.general_ledger import LedgerLine, VoucherCreate


@dataclass(frozen=True)
class LedgerAccount:
    id: UUID
    company_id: UUID
    account_type: str
    is_active: bool


@dataclass(frozen=True)
class MappedAccount:
    id: UUID
    company_id: UUID
    account_type: str
    is_active: bool
    party_id: UUID | None
    ledger: LedgerAccount


def _ledger(company_id: UUID, account: LedgerAccount) -> None:
    if account.company_id != company_id:
        raise ValueError("Ledger account does not belong to this company")
    if not account.is_active:
        raise ValueError("Ledger account is inactive")
    if account.account_type not in {"asset", "liability", "equity", "income", "expense"}:
        raise ValueError("Unsupported ledger account classification")


def _mapped(company_id: UUID, account: MappedAccount) -> LedgerAccount:
    if account.company_id != company_id:
        raise ValueError("Operational account does not belong to this company")
    if not account.is_active:
        raise ValueError("Operational account is inactive")
    if account.party_id is not None or account.account_type not in {"bank", "cash"}:
        raise ValueError("Only non-party bank or cash accounts are supported")
    _ledger(company_id, account.ledger)
    if account.ledger.account_type != "asset":
        raise ValueError("Bank and cash accounts must map to an asset ledger")
    return account.ledger


def plan_manual_cash_voucher(
    *,
    company_id: UUID,
    source_id: UUID,
    voucher_date: date,
    description: str,
    amount: Decimal,
    from_account: MappedAccount | None,
    to_account: MappedAccount | None,
    counterpart: LedgerAccount | None = None,
) -> VoucherCreate:
    """Build balanced lines from explicitly resolved, tenant-scoped accounts.

    The caller must lock and load the records from the database, and atomically
    post and link the returned voucher. This planner does neither.
    """
    if not from_account and not to_account:
        raise ValueError("Select a source or destination account")
    if from_account and to_account and from_account.id == to_account.id:
        raise ValueError("Source and destination accounts must differ")
    if from_account and to_account and counterpart is not None:
        raise ValueError("Transfers cannot have a counterpart ledger")
    if (from_account is None or to_account is None) and counterpart is None:
        raise ValueError("Select a counterpart ledger for an inflow or outflow")
    if isinstance(amount, (float, bool)) or not isinstance(amount, Decimal) or not amount.is_finite() or amount <= 0:
        raise ValueError("Amount must be a positive finite Decimal")

    source = _mapped(company_id, from_account) if from_account else None
    destination = _mapped(company_id, to_account) if to_account else None
    if counterpart:
        _ledger(company_id, counterpart)
    debit_account = destination or counterpart
    credit_account = source or counterpart
    assert debit_account is not None and credit_account is not None
    if debit_account.id == credit_account.id:
        raise ValueError("Debit and credit ledger accounts must differ")

    return VoucherCreate(
        voucher_date=voucher_date,
        description=description,
        source_type="account_transaction",
        source_id=str(source_id),
        lines=[
            LedgerLine(account_id=debit_account.id, debit=amount),
            LedgerLine(account_id=credit_account.id, credit=amount),
        ],
    )
