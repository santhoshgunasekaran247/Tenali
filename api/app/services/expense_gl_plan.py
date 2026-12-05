"""Non-posting expense voucher planning; no expense GL activation exists."""
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from uuid import UUID

from app.schemas.general_ledger import VoucherCreate
from app.services.manual_cash_posting_plan import LedgerAccount, MappedAccount, plan_manual_cash_voucher


@dataclass(frozen=True)
class ExpenseCategorySelection:
    company_id: UUID
    category: str
    ledger: LedgerAccount


def plan_expense_voucher(
    *,
    company_id: UUID,
    category: str,
    cash_transaction_id: UUID,
    voucher_date: date,
    description: str,
    amount: Decimal,
    cash_account: MappedAccount,
    selection: ExpenseCategorySelection,
) -> VoucherCreate:
    """Plan a gross expense only; the caller must verify an approved mapping.

    This does not calculate tax, check periods, write or link any source, or
    establish that a selection was approved. It must not be used to post until
    those checks and durable database guards exist.
    """
    if not isinstance(category, str) or not category or category != category.strip():
        raise ValueError("An explicit expense category is required")
    if not isinstance(selection, ExpenseCategorySelection):
        raise ValueError("An explicit expense category selection is required")
    if selection.company_id != company_id or selection.category != category:
        raise ValueError("Expense selection must match the company and exact category")
    if selection.ledger.account_type != "expense":
        raise ValueError("Expense category requires an expense ledger")
    return plan_manual_cash_voucher(
        company_id=company_id, source_id=cash_transaction_id, voucher_date=voucher_date,
        description=description, amount=amount, from_account=cash_account,
        to_account=None, counterpart=selection.ledger,
    )
