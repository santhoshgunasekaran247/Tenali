"""Disconnected planner for a possible zero-tax service invoice integration.

This module does not establish that its inputs are authoritative, check periods,
post vouchers, or connect to any operational workflow.
"""
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, localcontext
from uuid import UUID

from app.schemas.general_ledger import LedgerLine, VoucherCreate, VoucherReversal

ZERO = Decimal("0.00")
MAX_MONEY = Decimal("999999999999.99")
SCALE = Decimal("0.01")


@dataclass(frozen=True)
class Account:
    id: UUID
    company_id: UUID
    account_type: str
    active: bool


@dataclass(frozen=True)
class Policy:
    company_id: UUID
    receivable: Account
    revenue: Account
    reviewed_by: UUID
    service_only: bool
    zero_tax_only: bool


@dataclass(frozen=True)
class Line:
    taxable: Decimal
    tax: Decimal
    service_attested: bool
    product_id: UUID | None = None
    variant_id: UUID | None = None


@dataclass(frozen=True)
class Invoice:
    id: UUID
    company_id: UUID
    invoice_date: date
    subtotal: Decimal
    gst_total: Decimal
    total: Decimal
    amount_received: Decimal
    lines: tuple[Line, ...]
    status: str
    payment_history_clear: bool


def exact_money(value: Decimal, label: str) -> Decimal:
    if not isinstance(value, Decimal) or not value.is_finite() or not ZERO <= value <= MAX_MONEY:
        raise ValueError(f"{label} must be a non-negative, bounded Decimal")
    if value.as_tuple().exponent < -2:
        raise ValueError(f"{label} must not contain fractions of a paisa")
    with localcontext() as context:
        context.prec = max(context.prec, 32)
        return value.quantize(SCALE)


def require_uuid(value, label: str) -> None:
    if not isinstance(value, UUID) or value.int == 0:
        raise ValueError(f"{label} must be a non-zero UUID")


def validate_account_mappings(company_id: UUID, mappings: tuple[tuple[Account | None, str], ...]) -> None:
    mapped_ids = set()
    for account, kind in mappings:
        if account is None:
            continue
        require_uuid(account.id, f"{kind} account")
        if account.company_id != company_id or account.account_type != kind or account.active is not True:
            raise ValueError(f"An active tenant-owned {kind} account is required")
        if account.id in mapped_ids:
            raise ValueError("Each mapped account must be distinct")
        mapped_ids.add(account.id)


def plan_invoice(policy: Policy, invoice: Invoice) -> VoucherCreate:
    """Build a voucher only from explicitly attested, zero-tax, unpaid services."""
    for label, value in (("company", policy.company_id), ("reviewer", policy.reviewed_by),
                         ("invoice", invoice.id), ("invoice company", invoice.company_id),
                         ("receivable account", policy.receivable.id), ("revenue account", policy.revenue.id)):
        require_uuid(value, label)
    if policy.company_id != invoice.company_id:
        raise ValueError("Invoice does not belong to the policy company")
    for account, kind in ((policy.receivable, "asset"), (policy.revenue, "income")):
        if account.company_id != policy.company_id or account.account_type != kind or account.active is not True:
            raise ValueError(f"An active tenant-owned {kind} account is required")
    if policy.receivable.id == policy.revenue.id:
        raise ValueError("Receivable and revenue accounts must differ")
    if policy.service_only is not True or policy.zero_tax_only is not True:
        raise ValueError("Reviewed service-only and zero-tax-only policies are required")
    if invoice.status != "POSTED" or type(invoice.invoice_date) is not date:
        raise ValueError("A posted, dated invoice is required")
    if invoice.payment_history_clear is not True or exact_money(invoice.amount_received, "received") != ZERO:
        raise ValueError("Receipts, advances and unknown payment history are unsupported")
    subtotal = exact_money(invoice.subtotal, "subtotal")
    tax = exact_money(invoice.gst_total, "GST")
    total = exact_money(invoice.total, "total")
    if not 1 <= len(invoice.lines) <= 200 or tax != ZERO or subtotal <= ZERO or total != subtotal:
        raise ValueError("An itemized positive zero-tax invoice is required")
    with localcontext() as context:
        context.prec = max(context.prec, 32)
        line_total = ZERO
        for line in invoice.lines:
            if line.service_attested is not True or line.product_id is not None or line.variant_id is not None:
                raise ValueError("Every line must be explicitly attested as a non-stock service")
            if exact_money(line.tax, "line tax") != ZERO:
                raise ValueError("Taxed lines are unsupported")
            line_total += exact_money(line.taxable, "line taxable amount")
    if line_total != subtotal:
        raise ValueError("Line amounts do not match the invoice subtotal")
    return VoucherCreate(
        voucher_date=invoice.invoice_date,
        description=f"Service invoice {invoice.id}",
        source_type="sales_invoice",
        source_id=str(invoice.id),
        lines=[LedgerLine(account_id=policy.receivable.id, debit=total),
               LedgerLine(account_id=policy.revenue.id, credit=subtotal)],
    )


def plan_cancellation(invoice: Invoice, cancellation_date: date) -> VoucherReversal:
    """Describe a reversal; the caller must prove the original voucher linkage."""
    require_uuid(invoice.id, "invoice")
    require_uuid(invoice.company_id, "invoice company")
    if type(invoice.invoice_date) is not date or type(cancellation_date) is not date:
        raise ValueError("Invoice and cancellation dates are required")
    if cancellation_date < invoice.invoice_date:
        raise ValueError("Cancellation cannot precede the invoice")
    return VoucherReversal(
        voucher_date=cancellation_date,
        description=f"Cancelled service invoice {invoice.id}",
        source_type="sales_invoice_cancellation",
        source_id=str(invoice.id),
    )
