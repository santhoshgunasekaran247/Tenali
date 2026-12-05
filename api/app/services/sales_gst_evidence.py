"""Restricted, non-posting inspection of a stored sales GST document."""
import os
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation, localcontext
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import text

from app.services.period_lock_service import lock_period_for_write
from app.services.reviewer_session_proof import ReviewerProofUnavailable, bind_reviewer_session
from app.services.sales_gl_plan import exact_money


@dataclass(frozen=True)
class SalesGstEvidenceLine:
    taxable: Decimal
    cgst: Decimal
    sgst: Decimal
    igst: Decimal
    product_or_variant_present: bool


@dataclass(frozen=True)
class SalesGstEvidence:
    invoice_id: UUID
    invoice_date: date
    status: str
    subtotal: Decimal
    cgst: Decimal
    sgst: Decimal
    igst: Decimal
    total: Decimal
    amount_received: Decimal
    product_lines_present: bool
    period_closed: bool
    lines: tuple[SalesGstEvidenceLine, ...]
    invoice_cash_transaction_present: bool
    receivable_payment_present: bool
    sales_voucher_link_present: bool


def _money(value, label):
    if not isinstance(value, (str, Decimal)) or len(str(value)) > 64:
        raise ValueError(f"Invalid {label}")
    try:
        return exact_money(Decimal(value), label)
    except (InvalidOperation, ValueError):
        raise ValueError(f"Invalid {label}") from None


def _summarize(row):
    doc = row["document_data"]
    if not isinstance(doc, dict) or doc.get("gst_registered") is not True:
        raise ValueError("A registered seller document snapshot is required")
    lines = doc.get("lines")
    if not isinstance(lines, list) or not 1 <= len(lines) <= 200:
        raise ValueError("An itemized invoice snapshot is required")
    with localcontext() as context:
        context.prec = max(context.prec, 32)
        sums = [Decimal(0)] * 4
        product_lines = False
        evidence_lines = []
        for line in lines:
            if not isinstance(line, dict):
                raise ValueError("Invalid invoice line")
            amounts = tuple(_money(line.get(name), name) for name in ("taxable", "cgst", "sgst", "igst"))
            if _money(line.get("total"), "line total") != sum(amounts, Decimal(0)):
                raise ValueError("Invoice line total and GST components do not match")
            for index, amount in enumerate(amounts):
                sums[index] += amount
            product_present = any(line.get(name) is not None and line.get(name) != ""
                                  for name in ("product_id", "variant_id"))
            product_lines |= product_present
            evidence_lines.append(SalesGstEvidenceLine(*amounts, product_present))
        subtotal, cgst, sgst, igst = sums
        gst = cgst + sgst + igst
        total = subtotal + gst
        if (subtotal <= 0 or gst <= 0
                or subtotal != _money(row["subtotal"], "invoice subtotal")
                or gst != _money(row["gst_total"], "invoice GST")
                or total != _money(row["total"], "invoice total")
                or subtotal != _money(doc.get("subtotal"), "document subtotal")
                or gst != _money(doc.get("gst_total"), "document GST")
                or total != _money(doc.get("total"), "document total")):
            raise ValueError("Invoice and document GST totals do not match")
    return SalesGstEvidence(row["id"], row["invoice_date"], row["status"], subtotal, cgst, sgst, igst,
                            total, _money(row["amount_received"], "amount received"),
                            product_lines, row["period_closed"], tuple(evidence_lines),
                            row["invoice_cash_transaction_present"], row["receivable_payment_present"],
                            row["sales_voucher_link_present"])


def inspect_invoice(db, invoice_id: UUID) -> SalesGstEvidence:
    """Inspect one snapshot; this neither approves nor authorizes any posting."""
    if os.environ.get("TENALI_SALES_GST_EVIDENCE_ENABLED", "").lower() != "true":
        raise HTTPException(404, "Sales GST evidence is unavailable")
    identity = db.info.get("tenant_context") or {}
    if identity.get("role") not in {"owner", "admin"} or db.info.get("reviewer_proof_required") is not True:
        raise HTTPException(403, "A protected tenant reviewer session is required")
    try:
        company = UUID(str(identity.get("company_id")))
        reviewer = UUID(str(identity.get("user_id")))
        invoice_id = UUID(str(invoice_id))
        if not company.int or not reviewer.int or not invoice_id.int:
            raise ValueError
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(403, "Tenant, reviewer and invoice identities are required") from None
    lock_period_for_write(db, str(company), "Sales GST evidence")
    if not db.execute(text("select to_regprocedure('public.tenali_reviewer_gate_proof(uuid,uuid)') is not null")).scalar_one():
        raise HTTPException(503, "Sales GST reviewer proof is unavailable")
    try:
        if not bind_reviewer_session(db.connection(), company, reviewer, db.info.get("reviewer_cookie")):
            raise HTTPException(401, "A valid reviewer session is required")
    except ReviewerProofUnavailable:
        raise HTTPException(503, "Sales GST reviewer proof is unavailable") from None
    if not db.execute(text("select public.tenali_reviewer_gate_proof(:company,:reviewer)"),
                      {"company": company, "reviewer": reviewer}).scalar_one():
        raise HTTPException(403, "Tenant reviewer proof is required")
    row = db.execute(text("""
        select i.id,i.invoice_date,i.status,i.subtotal,i.gst_total,i.total,i.amount_received,i.document_data,
            exists(select 1 from accounting_period_locks p where p.company_id=i.company_id and p.is_active
                and i.invoice_date between p.period_start and p.period_end) as period_closed,
            exists(select 1 from account_transactions t where t.company_id=i.company_id
                and t.source_type='invoice' and t.source_id=i.id) as invoice_cash_transaction_present,
            exists(select 1 from receivable_payments rp join receivables r
                on r.id=rp.receivable_id and r.company_id=rp.company_id
                where rp.company_id=i.company_id and r.invoice_id=i.id) as receivable_payment_present,
            i.sales_gl_voucher_id is not null as sales_voucher_link_present
        from invoices i where i.company_id=:company and i.id=:invoice
    """), {"company": company, "invoice": invoice_id}).mappings().first()
    if row is None:
        raise HTTPException(404, "Invoice not found")
    try:
        return _summarize(row)
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
