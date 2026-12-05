import unittest
from dataclasses import replace
from datetime import date
from decimal import Decimal, localcontext
from uuid import UUID

from app.services.sales_gl_plan import Account, Invoice, Line, Policy, plan_cancellation, plan_invoice

COMPANY = UUID(int=1)
OTHER = UUID(int=2)
AR = UUID(int=3)
INCOME = UUID(int=4)
INVOICE = UUID(int=5)
REVIEWER = UUID(int=6)


def example():
    policy = Policy(COMPANY, Account(AR, COMPANY, "asset", True),
                    Account(INCOME, COMPANY, "income", True), REVIEWER, True, True)
    invoice = Invoice(INVOICE, COMPANY, date(2026, 1, 1), Decimal("125.00"), Decimal("0"),
                      Decimal("125.00"), Decimal("0"),
                      (Line(Decimal("100.00"), Decimal("0"), True),
                       Line(Decimal("25.00"), Decimal("0"), True)), "POSTED", True)
    return policy, invoice


class SalesPlanTests(unittest.TestCase):
    def test_explicit_service_invoice_has_stable_balanced_source(self):
        policy, invoice = example()
        voucher = plan_invoice(policy, invoice)
        self.assertEqual(voucher, plan_invoice(policy, invoice))
        self.assertEqual((voucher.source_type, voucher.source_id), ("sales_invoice", str(INVOICE)))
        self.assertEqual([(line.account_id, line.debit, line.credit) for line in voucher.lines],
                         [(AR, Decimal("125.00"), Decimal("0")),
                          (INCOME, Decimal("0"), Decimal("125.00"))])

    def test_rejects_unreviewed_or_cross_tenant_mappings(self):
        policy, invoice = example()
        invalid = (
            replace(policy, company_id=OTHER),
            replace(policy, reviewed_by=UUID(int=0)),
            replace(policy, service_only=False),
            replace(policy, zero_tax_only=False),
            replace(policy, receivable=replace(policy.receivable, company_id=OTHER)),
            replace(policy, revenue=replace(policy.revenue, account_type="asset")),
            replace(policy, revenue=replace(policy.revenue, active=False)),
            replace(policy, revenue=replace(policy.revenue, id=AR)),
        )
        for item in invalid:
            with self.subTest(policy=item), self.assertRaises(ValueError):
                plan_invoice(item, invoice)

    def test_rejects_stock_unattested_lines_and_missing_lines(self):
        policy, invoice = example()
        for lines in ((), (replace(invoice.lines[0], product_id=UUID(int=7)),),
                      (replace(invoice.lines[0], variant_id=UUID(int=8)),),
                      (replace(invoice.lines[0], service_attested=False),)):
            with self.subTest(lines=lines), self.assertRaises(ValueError):
                plan_invoice(policy, replace(invoice, lines=lines))

    def test_rejects_tax_payments_and_unknown_payment_history(self):
        policy, invoice = example()
        invalid = (
            replace(invoice, gst_total=Decimal("1.00"), total=Decimal("126.00")),
            replace(invoice, lines=(replace(invoice.lines[0], tax=Decimal("1.00")), invoice.lines[1])),
            replace(invoice, amount_received=Decimal("1.00")),
            replace(invoice, payment_history_clear=False),
        )
        for item in invalid:
            with self.subTest(invoice=item), self.assertRaises(ValueError):
                plan_invoice(policy, item)

    def test_rejects_inconsistent_or_inexact_amounts(self):
        policy, invoice = example()
        invalid = (replace(invoice, total=Decimal("124.00")),
                   replace(invoice, subtotal=Decimal("126.00")),
                   replace(invoice, total=Decimal("NaN")),
                   replace(invoice, total=Decimal("125.001")),
                   replace(invoice, total=125.0))
        for item in invalid:
            with self.subTest(invoice=item), self.assertRaises(ValueError):
                plan_invoice(policy, item)

    def test_exact_line_totals_with_low_decimal_precision(self):
        policy, invoice = example()
        invoice = replace(invoice, subtotal=Decimal("10000"), total=Decimal("10000"),
                          lines=(Line(Decimal("10000"), Decimal("0"), True),))
        with localcontext() as context:
            context.prec = 4
            voucher = plan_invoice(policy, invoice)
            self.assertEqual(voucher.lines[0].debit, Decimal("10000.00"))
            mismatched = replace(invoice, lines=invoice.lines + (Line(Decimal("0.01"), Decimal("0"), True),))
            with self.assertRaisesRegex(ValueError, "Line amounts do not match"):
                plan_invoice(policy, mismatched)

    def test_exact_sum_at_service_line_limit(self):
        policy, invoice = example()
        line = Line(Decimal("4999999999.99"), Decimal("0"), True)
        invoice = replace(invoice, subtotal=Decimal("999999999998.00"),
                          total=Decimal("999999999998.00"), lines=(line,) * 200)
        with localcontext() as context:
            context.prec = 4
            self.assertEqual(plan_invoice(policy, invoice).lines[0].debit, Decimal("999999999998.00"))
            mismatched = replace(invoice, lines=invoice.lines[:-1] + (
                replace(line, taxable=Decimal("4999999999.98")),))
            with self.assertRaisesRegex(ValueError, "Line amounts do not match"):
                plan_invoice(policy, mismatched)

    def test_cancellation_reference_is_stable_and_date_checked(self):
        _, invoice = example()
        reversal = plan_cancellation(invoice, date(2026, 1, 2))
        self.assertEqual(reversal, plan_cancellation(invoice, date(2026, 1, 2)))
        self.assertEqual((reversal.source_type, reversal.source_id),
                         ("sales_invoice_cancellation", str(INVOICE)))
        with self.assertRaises(ValueError):
            plan_cancellation(invoice, date(2025, 12, 31))


if __name__ == "__main__":
    unittest.main()
