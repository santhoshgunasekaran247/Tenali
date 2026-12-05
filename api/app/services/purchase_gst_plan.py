"""Unwired planner for explicitly reviewed GST on unpaid service purchases."""
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, localcontext
from typing import Literal
from uuid import UUID

from app.schemas.general_ledger import LedgerLine, VoucherCreate
from app.services.sales_gl_plan import Account, exact_money, require_uuid, validate_account_mappings


@dataclass(frozen=True)
class GstPolicy:
    company_id: UUID
    payable: Account
    expense: Account
    cgst_input: Account | None
    sgst_input: Account | None
    igst_input: Account | None
    reviewed_by: UUID


@dataclass(frozen=True)
class GstReview:
    treatment: Literal["recoverable_input_tax", "nonrecoverable_cost"]
    cgst: Decimal
    sgst: Decimal
    igst: Decimal
    reviewed_by: UUID


@dataclass(frozen=True)
class ServiceLine:
    taxable: Decimal
    gst: Decimal
    service_attested: bool
    product_id: UUID | None = None
    variant_id: UUID | None = None


@dataclass(frozen=True)
class GstPurchase:
    id: UUID
    company_id: UUID
    purchase_date: date
    subtotal: Decimal
    gst_total: Decimal
    total: Decimal
    amount_paid: Decimal
    gst_registered: bool
    status: str
    payment_history_clear: bool
    lines: tuple[ServiceLine, ...]
    review: GstReview


def plan_service_purchase(policy: GstPolicy, purchase: GstPurchase) -> VoucherCreate:
    """Calculate a candidate voucher, without authorizing or posting it."""
    if not isinstance(purchase.review, GstReview):
        raise ValueError("An explicit whole-bill GST review is required")
    for label, value in (("company", policy.company_id), ("policy reviewer", policy.reviewed_by),
                         ("purchase", purchase.id), ("purchase company", purchase.company_id),
                         ("GST reviewer", purchase.review.reviewed_by)):
        require_uuid(value, label)
    if policy.company_id != purchase.company_id:
        raise ValueError("Purchase does not belong to the policy company")
    accounts = ((policy.payable, "liability"), (policy.expense, "expense"),
                (policy.cgst_input, "asset"), (policy.sgst_input, "asset"), (policy.igst_input, "asset"))
    validate_account_mappings(policy.company_id, accounts)
    if policy.payable is None or policy.expense is None:
        raise ValueError("Payable and expense accounts are required")
    if type(purchase.purchase_date) is not date or purchase.status != "POSTED":
        raise ValueError("A posted, dated purchase is required")
    if type(purchase.gst_registered) is not bool:
        raise ValueError("The business GST registration status is required")
    if purchase.payment_history_clear is not True or exact_money(purchase.amount_paid, "paid") != 0:
        raise ValueError("Payments and unknown payment history are unsupported")
    if not 1 <= len(purchase.lines) <= 200:
        raise ValueError("An itemized service purchase is required")

    subtotal = exact_money(purchase.subtotal, "subtotal")
    gst = exact_money(purchase.gst_total, "GST")
    total = exact_money(purchase.total, "total")
    components = tuple(exact_money(value, name) for name, value in (
        ("CGST", purchase.review.cgst), ("SGST", purchase.review.sgst), ("IGST", purchase.review.igst)))
    with localcontext() as context:
        context.prec = max(context.prec, 32)
        if subtotal <= 0 or gst <= 0 or subtotal + gst != total or sum(components, Decimal(0)) != gst:
            raise ValueError("Purchase totals and reviewed GST components must match exactly")
        taxable_sum = Decimal(0)
        gst_sum = Decimal(0)
        for line in purchase.lines:
            if line.service_attested is not True or line.product_id is not None or line.variant_id is not None:
                raise ValueError("Every line must be explicitly attested as a non-stock service")
            taxable_sum += exact_money(line.taxable, "line taxable amount")
            gst_sum += exact_money(line.gst, "line GST")
        if taxable_sum != subtotal or gst_sum != gst:
            raise ValueError("Line amounts do not match purchase totals")

    treatment = purchase.review.treatment
    if treatment not in ("recoverable_input_tax", "nonrecoverable_cost"):
        raise ValueError("An explicit whole-bill GST treatment is required")
    if treatment == "recoverable_input_tax" and not purchase.gst_registered:
        raise ValueError("Recoverable input GST requires a registered business")
    lines = [LedgerLine(account_id=policy.expense.id, debit=subtotal if treatment == "recoverable_input_tax" else total)]
    if treatment == "recoverable_input_tax":
        for amount, account in zip(components, (policy.cgst_input, policy.sgst_input, policy.igst_input)):
            if amount:
                if account is None:
                    raise ValueError("Every nonzero recoverable GST component requires its own input account")
                lines.append(LedgerLine(account_id=account.id, debit=amount))
    lines.append(LedgerLine(account_id=policy.payable.id, credit=total))
    return VoucherCreate(voucher_date=purchase.purchase_date, description=f"Reviewed GST service purchase {purchase.id}",
                         source_type="purchase_service_gst", source_id=str(purchase.id), lines=lines)
