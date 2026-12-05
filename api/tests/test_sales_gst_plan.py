import unittest
from dataclasses import replace
from datetime import date
from decimal import Decimal, localcontext
from unittest.mock import Mock
from uuid import UUID

from app.schemas.general_ledger import VoucherCreate
from app.services import general_ledger
from app.services.sales_gl_plan import Account
from app.services.sales_gst_plan import (
    GstSalesInvoice, GstSalesLine, GstSalesPolicy, GstSalesVoucherCandidate,
    GstSalesVoucherLineCandidate, plan_service_invoice,
)

COMPANY, AR, REVENUE, CGST, SGST, IGST, INVOICE, REVIEWER = (UUID(int=i) for i in range(1, 9))


def example():
    policy = GstSalesPolicy(
        COMPANY, Account(AR, COMPANY, "asset", True), Account(REVENUE, COMPANY, "income", True),
        Account(CGST, COMPANY, "liability", True), Account(SGST, COMPANY, "liability", True),
        Account(IGST, COMPANY, "liability", True), REVIEWER)
    invoice = GstSalesInvoice(
        INVOICE, COMPANY, date(2026, 1, 1), Decimal("100"), Decimal("18"), Decimal("118"),
        Decimal("0"), True, "POSTED", True,
        (GstSalesLine(Decimal("100"), Decimal("9"), Decimal("9"), Decimal("0"), True),))
    return policy, invoice


class SalesGstPlanTests(unittest.TestCase):
    def test_registered_service_invoice_plans_exact_output_components(self):
        policy, invoice = example()
        voucher = plan_service_invoice(policy, invoice)
        self.assertIsInstance(voucher, GstSalesVoucherCandidate)
        self.assertNotIsInstance(voucher, VoucherCreate)
        self.assertFalse(hasattr(voucher, "model_dump"))
        with self.assertRaises(AttributeError):
            voucher.voucher_date = date(2026, 1, 2)
        with self.assertRaises(AttributeError):
            voucher.lines[0].debit = Decimal("0")
        db = Mock()
        db.info = {"tenant_context": {"company_id": str(COMPANY)}}
        with self.assertRaises(AttributeError):
            general_ledger.post_voucher(db, COMPANY, voucher)
        db.execute.assert_not_called()
        self.assertEqual((voucher.source_type, voucher.source_id), ("sales_invoice_gst", str(INVOICE)))
        self.assertEqual([(line.account_id, line.debit, line.credit) for line in voucher.lines], [
            (AR, Decimal("118"), Decimal("0")), (REVENUE, Decimal("0"), Decimal("100")),
            (CGST, Decimal("0"), Decimal("9")), (SGST, Decimal("0"), Decimal("9"))])
        igst_line = replace(invoice.lines[0], cgst=Decimal("0"), sgst=Decimal("0"), igst=Decimal("18"))
        interstate = plan_service_invoice(policy, replace(invoice, lines=(igst_line,)))
        self.assertEqual([(line.account_id, line.debit, line.credit) for line in interstate.lines], [
            (AR, Decimal("118"), Decimal("0")), (REVENUE, Decimal("0"), Decimal("100")),
            (IGST, Decimal("0"), Decimal("18"))])
        odd_line = GstSalesLine(Decimal("0.05"), Decimal("0.01"), Decimal("0"), Decimal("0"), True)
        odd = plan_service_invoice(policy, replace(invoice, subtotal=Decimal("0.05"), gst_total=Decimal("0.01"),
                                                    total=Decimal("0.06"), lines=(odd_line,)))
        self.assertEqual([(line.account_id, line.debit, line.credit) for line in odd.lines], [
            (AR, Decimal("0.06"), Decimal("0")), (REVENUE, Decimal("0"), Decimal("0.05")),
            (CGST, Decimal("0"), Decimal("0.01"))])

    def test_rejects_missing_or_unsafe_account_mappings(self):
        policy, invoice = example()
        invalid = (
            replace(policy, company_id=UUID(int=99)), replace(policy, reviewed_by=UUID(int=0)),
            replace(policy, receivable=replace(policy.receivable, company_id=UUID(int=99))),
            replace(policy, revenue=replace(policy.revenue, account_type="asset")),
            replace(policy, cgst_output=replace(policy.cgst_output, active=False)),
            replace(policy, sgst_output=replace(policy.sgst_output, id=CGST)),
            replace(policy, cgst_output=None),
        )
        for item in invalid:
            with self.subTest(policy=item), self.assertRaises(ValueError):
                plan_service_invoice(item, invoice)
        plan_service_invoice(replace(policy, igst_output=None), invoice)

    def test_rejects_unregistered_paid_stock_or_mismatched_invoice(self):
        policy, invoice = example()
        invalid = (
            replace(invoice, company_id=UUID(int=99)), replace(invoice, gst_registered=False),
            replace(invoice, gst_registered=None), replace(invoice, payment_history_clear=False),
            replace(invoice, amount_received=Decimal("1")), replace(invoice, status="CANCELLED"),
            replace(invoice, total=Decimal("117")), replace(invoice, gst_total=Decimal("17")),
            replace(invoice, lines=()),
            replace(invoice, lines=(replace(invoice.lines[0], product_id=UUID(int=99)),)),
            replace(invoice, lines=(replace(invoice.lines[0], service_attested=False),)),
            replace(invoice, lines=(replace(invoice.lines[0], taxable=Decimal("99")),)),
            replace(invoice, lines=(replace(invoice.lines[0], cgst=Decimal("8")),)),
            replace(invoice, subtotal=Decimal("100.001")), replace(invoice, total=Decimal("NaN")),
            replace(invoice, total=118.0),
        )
        for item in invalid:
            with self.subTest(invoice=item), self.assertRaises(ValueError):
                plan_service_invoice(policy, item)

    def test_line_limit_and_decimal_precision(self):
        policy, invoice = example()
        line = GstSalesLine(Decimal("5000"), Decimal("450"), Decimal("450"), Decimal("0"), True)
        invoice = replace(invoice, subtotal=Decimal("1000000"), gst_total=Decimal("180000"),
                          total=Decimal("1180000"), lines=(line,) * 200)
        with localcontext() as context:
            context.prec = 4
            voucher = plan_service_invoice(policy, invoice)
            self.assertEqual(voucher.lines[0].debit, Decimal("1180000"))
            with self.assertRaises(ValueError):
                plan_service_invoice(policy, replace(invoice, lines=invoice.lines + (line,)))

    def test_candidate_rejects_unbalanced_or_invalid_lines(self):
        with self.assertRaisesRegex(ValueError, "must balance"):
            GstSalesVoucherCandidate(date(2026, 1, 1), "Candidate", "sales_invoice_gst", str(INVOICE), (
                plan_service_invoice(*example()).lines[0],
            ))
        with self.assertRaisesRegex(ValueError, "exactly one positive side"):
            GstSalesVoucherLineCandidate(AR, Decimal(0), Decimal(0))


if __name__ == "__main__":
    unittest.main()
