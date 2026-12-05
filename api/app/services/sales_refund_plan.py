"""Unwired calculations for a customer refund liability and later cash payout.

This does not verify invoice or payment evidence, authorize a refund, post
vouchers, or change the existing cancellation and settlement workflows.
"""
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, localcontext
from uuid import UUID

from app.schemas.general_ledger import LedgerLine, VoucherCreate
from app.services.sales_gl_plan import Account, exact_money, require_uuid, validate_account_mappings


@dataclass(frozen=True)
class RefundPolicy:
    company_id: UUID
    receivable: Account
    refund_liability: Account
    cash: Account
    reviewed_by: UUID


@dataclass(frozen=True)
class CancelledSale:
    company_id: UUID
    invoice_id: UUID
    invoice_date: date
    cancellation_date: date
    invoice_total: Decimal
    collected: Decimal


def _validate(policy: RefundPolicy, sale: CancelledSale) -> Decimal:
    for label, value in (("company", policy.company_id), ("reviewer", policy.reviewed_by),
                         ("invoice", sale.invoice_id), ("invoice company", sale.company_id)):
        require_uuid(value, label)
    if policy.company_id != sale.company_id:
        raise ValueError("Invoice does not belong to the policy company")
    mappings = ((policy.receivable, "asset"), (policy.refund_liability, "liability"), (policy.cash, "asset"))
    if any(not isinstance(account, Account) for account, _ in mappings):
        raise ValueError("Receivable, refund liability and cash mappings are required")
    validate_account_mappings(policy.company_id, mappings)
    if type(sale.invoice_date) is not date or type(sale.cancellation_date) is not date:
        raise ValueError("Invoice and cancellation dates are required")
    if sale.cancellation_date < sale.invoice_date:
        raise ValueError("Cancellation cannot precede the invoice")
    total = exact_money(sale.invoice_total, "invoice total")
    collected = exact_money(sale.collected, "collected")
    if total <= 0 or collected <= 0 or collected > total:
        raise ValueError("Collected amount must be positive and no greater than the invoice total")
    return collected


def plan_refund_obligation(policy: RefundPolicy, sale: CancelledSale) -> VoucherCreate:
    """Reclassify the collected amount after the original sale is reversed."""
    amount = _validate(policy, sale)
    return VoucherCreate(
        voucher_date=sale.cancellation_date,
        description=f"Customer refund obligation for invoice {sale.invoice_id}",
        source_type="sales_refund_obligation",
        source_id=str(sale.invoice_id),
        lines=[LedgerLine(account_id=policy.receivable.id, debit=amount),
               LedgerLine(account_id=policy.refund_liability.id, credit=amount)],
    )


def plan_refund_payment(policy: RefundPolicy, sale: CancelledSale, *, payment_id: UUID,
                        payment_date: date, amount: Decimal, previously_refunded: Decimal) -> VoucherCreate:
    """Calculate a payout against an existing, fully evidenced refund obligation."""
    collected = _validate(policy, sale)
    require_uuid(payment_id, "refund payment")
    if type(payment_date) is not date or payment_date < sale.cancellation_date:
        raise ValueError("Refund payment cannot precede cancellation")
    payout = exact_money(amount, "refund payment")
    previous = exact_money(previously_refunded, "previously refunded")
    with localcontext() as context:
        context.prec = max(context.prec, 32)
        if payout <= 0 or previous + payout > collected:
            raise ValueError("Refund payment exceeds the outstanding obligation")
    return VoucherCreate(
        voucher_date=payment_date,
        description=f"Customer refund payment for invoice {sale.invoice_id}",
        source_type="sales_refund_payment",
        source_id=str(payment_id),
        lines=[LedgerLine(account_id=policy.refund_liability.id, debit=payout),
               LedgerLine(account_id=policy.cash.id, credit=payout)],
    )
