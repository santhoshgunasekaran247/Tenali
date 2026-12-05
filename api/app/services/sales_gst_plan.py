"""Unwired planner for GST on unpaid non-stock service invoices."""
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, localcontext
from uuid import UUID

from app.services.sales_gl_plan import Account, exact_money, require_uuid, validate_account_mappings


@dataclass(frozen=True)
class GstSalesVoucherLineCandidate:
    account_id: UUID
    debit: Decimal
    credit: Decimal

    def __post_init__(self):
        require_uuid(self.account_id, "candidate account")
        debit = exact_money(self.debit, "candidate debit")
        credit = exact_money(self.credit, "candidate credit")
        if (debit > 0) == (credit > 0):
            raise ValueError("A candidate line must have exactly one positive side")


@dataclass(frozen=True)
class GstSalesVoucherCandidate:
    voucher_date: date
    description: str
    source_type: str
    source_id: str
    lines: tuple[GstSalesVoucherLineCandidate, ...]

    def __post_init__(self):
        if (type(self.voucher_date) is not date or type(self.lines) is not tuple
                or not 1 <= len(self.lines) <= 500
                or any(type(line) is not GstSalesVoucherLineCandidate for line in self.lines)):
            raise ValueError("A dated candidate with ledger lines is required")
        with localcontext() as context:
            context.prec = max(context.prec, 32)
            debits = sum((line.debit for line in self.lines), Decimal(0))
            credits = sum((line.credit for line in self.lines), Decimal(0))
            if debits != credits:
                raise ValueError("Candidate debits and credits must balance")


@dataclass(frozen=True)
class GstSalesPolicy:
    company_id: UUID
    receivable: Account
    revenue: Account
    cgst_output: Account | None
    sgst_output: Account | None
    igst_output: Account | None
    reviewed_by: UUID


@dataclass(frozen=True)
class GstSalesLine:
    taxable: Decimal
    cgst: Decimal
    sgst: Decimal
    igst: Decimal
    service_attested: bool
    product_id: UUID | None = None
    variant_id: UUID | None = None


@dataclass(frozen=True)
class GstSalesInvoice:
    id: UUID
    company_id: UUID
    invoice_date: date
    subtotal: Decimal
    gst_total: Decimal
    total: Decimal
    amount_received: Decimal
    gst_registered: bool
    status: str
    payment_history_clear: bool
    lines: tuple[GstSalesLine, ...]


def plan_service_invoice(policy: GstSalesPolicy, invoice: GstSalesInvoice) -> GstSalesVoucherCandidate:
    """Calculate immutable candidate data without granting posting authorization."""
    for label, value in (("company", policy.company_id), ("policy reviewer", policy.reviewed_by),
                         ("invoice", invoice.id), ("invoice company", invoice.company_id)):
        require_uuid(value, label)
    if invoice.company_id != policy.company_id:
        raise ValueError("Invoice does not belong to the policy company")
    if policy.receivable is None or policy.revenue is None:
        raise ValueError("Receivable and revenue accounts are required")
    validate_account_mappings(policy.company_id, (
        (policy.receivable, "asset"), (policy.revenue, "income"), (policy.cgst_output, "liability"),
        (policy.sgst_output, "liability"), (policy.igst_output, "liability")))
    if invoice.gst_registered is not True:
        raise ValueError("A GST-registered business is required for taxed invoices")
    if type(invoice.invoice_date) is not date or invoice.status != "POSTED":
        raise ValueError("A posted, dated invoice is required")
    if invoice.payment_history_clear is not True or exact_money(invoice.amount_received, "received") != 0:
        raise ValueError("Receipts, advances and unknown payment history are unsupported")
    if not 1 <= len(invoice.lines) <= 200:
        raise ValueError("An itemized service invoice is required")
    subtotal = exact_money(invoice.subtotal, "subtotal")
    gst = exact_money(invoice.gst_total, "GST")
    total = exact_money(invoice.total, "total")
    with localcontext() as context:
        context.prec = max(context.prec, 32)
        taxable_sum = Decimal(0)
        components = [Decimal(0), Decimal(0), Decimal(0)]
        for line in invoice.lines:
            if line.service_attested is not True or line.product_id is not None or line.variant_id is not None:
                raise ValueError("Every line must be explicitly attested as a non-stock service")
            taxable_sum += exact_money(line.taxable, "line taxable amount")
            for index, (name, value) in enumerate((("CGST", line.cgst), ("SGST", line.sgst), ("IGST", line.igst))):
                components[index] += exact_money(value, name)
        if subtotal <= 0 or gst <= 0 or subtotal + gst != total or taxable_sum != subtotal \
                or sum(components, Decimal(0)) != gst:
            raise ValueError("Invoice totals and GST components must match exactly")
    lines = [GstSalesVoucherLineCandidate(account_id=policy.receivable.id, debit=total, credit=Decimal(0)),
             GstSalesVoucherLineCandidate(account_id=policy.revenue.id, debit=Decimal(0), credit=subtotal)]
    for amount, account in zip(components, (policy.cgst_output, policy.sgst_output, policy.igst_output)):
        if amount:
            if account is None:
                raise ValueError("Every nonzero GST component requires its own output account")
            lines.append(GstSalesVoucherLineCandidate(account_id=account.id, debit=Decimal(0), credit=amount))
    return GstSalesVoucherCandidate(voucher_date=invoice.invoice_date,
                                    description=f"GST service invoice {invoice.id}",
                                    source_type="sales_invoice_gst", source_id=str(invoice.id),
                                    lines=tuple(lines))
