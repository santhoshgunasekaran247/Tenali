import unittest
from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal, localcontext
from uuid import UUID

from app.services.sales_gl_plan import Account
from app.services.sales_refund_plan import (
    CancelledSale,
    RefundPolicy,
    plan_refund_obligation,
    plan_refund_payment,
)


COMPANY, AR, LIABILITY, CASH, REVIEWER, INVOICE, PAYMENT = (UUID(int=i) for i in range(1, 8))


def example():
    policy = RefundPolicy(COMPANY, Account(AR, COMPANY, "asset", True),
                          Account(LIABILITY, COMPANY, "liability", True),
                          Account(CASH, COMPANY, "asset", True), REVIEWER)
    sale = CancelledSale(COMPANY, INVOICE, date(2026, 1, 1), date(2026, 1, 3),
                         Decimal("118"), Decimal("40"))
    return policy, sale


class SalesRefundPlanTests(unittest.TestCase):
    def test_partial_collection_becomes_a_liability_then_a_cash_payout(self):
        policy, sale = example()
        obligation = plan_refund_obligation(policy, sale)
        self.assertEqual((obligation.voucher_date, obligation.source_type, obligation.source_id),
                         (sale.cancellation_date, "sales_refund_obligation", str(INVOICE)))
        self.assertEqual([(line.account_id, line.debit, line.credit) for line in obligation.lines],
                         [(AR, Decimal("40"), 0), (LIABILITY, 0, Decimal("40"))])
        payout = plan_refund_payment(policy, sale, payment_id=PAYMENT, payment_date=date(2026, 1, 4),
                                     amount=Decimal("15"), previously_refunded=Decimal("25"))
        self.assertEqual((payout.source_type, payout.source_id), ("sales_refund_payment", str(PAYMENT)))
        self.assertEqual([(line.account_id, line.debit, line.credit) for line in payout.lines],
                         [(LIABILITY, Decimal("15"), 0), (CASH, 0, Decimal("15"))])

    def test_paid_sale_cancellation_and_refund_balance_in_both_stages(self):
        policy, sale = example()
        revenue, tax = UUID(int=8), UUID(int=9)
        balances = {AR: Decimal(0), LIABILITY: Decimal(0), CASH: Decimal(0),
                    revenue: Decimal(0), tax: Decimal(0)}
        for account, debit, credit in (
            (AR, 118, 0), (revenue, 0, 100), (tax, 0, 18),
            (CASH, 40, 0), (AR, 0, 40),
            (AR, 0, 118), (revenue, 100, 0), (tax, 18, 0),
        ):
            balances[account] += Decimal(debit) - Decimal(credit)
        for line in plan_refund_obligation(policy, sale).lines:
            balances[line.account_id] += line.debit - line.credit
        self.assertEqual(balances, {AR: 0, LIABILITY: -40, CASH: 40, revenue: 0, tax: 0})
        payout = plan_refund_payment(policy, sale, payment_id=PAYMENT, payment_date=date(2026, 1, 4),
                                     amount=Decimal("40"), previously_refunded=Decimal("0"))
        for line in payout.lines:
            balances[line.account_id] += line.debit - line.credit
        self.assertTrue(all(value == 0 for value in balances.values()))

    def test_rejects_unreviewed_cross_tenant_or_unsafe_mappings(self):
        policy, sale = example()
        for invalid in (
            replace(policy, reviewed_by=UUID(int=0)),
            replace(policy, company_id=UUID(int=99)),
            replace(policy, receivable=replace(policy.receivable, company_id=UUID(int=99))),
            replace(policy, refund_liability=replace(policy.refund_liability, account_type="income")),
            replace(policy, cash=replace(policy.cash, active=False)),
            replace(policy, cash=replace(policy.cash, id=AR)),
        ):
            with self.subTest(policy=invalid), self.assertRaises(ValueError):
                plan_refund_obligation(invalid, sale)

    def test_rejects_missing_dates_invalid_money_and_excess_refunds(self):
        policy, sale = example()
        for invalid in (
            replace(sale, invoice_date=datetime(2026, 1, 1)),
            replace(sale, cancellation_date=date(2025, 12, 31)),
            replace(sale, collected=Decimal("119")),
            replace(sale, collected=Decimal("0")),
            replace(sale, collected=Decimal("1.001")),
            replace(sale, collected=Decimal("NaN")),
            replace(sale, invoice_total=118.0),
        ):
            with self.subTest(sale=invalid), self.assertRaises(ValueError):
                plan_refund_obligation(policy, invalid)
        for overrides in (
            {"payment_id": UUID(int=0)},
            {"payment_date": date(2026, 1, 2)},
            {"amount": Decimal("0")},
            {"amount": Decimal("15.01")},
            {"previously_refunded": Decimal("-1")},
        ):
            params = {"payment_id": PAYMENT, "payment_date": date(2026, 1, 4),
                      "amount": Decimal("15"), "previously_refunded": Decimal("25"), **overrides}
            with self.subTest(params=params), self.assertRaises(ValueError):
                plan_refund_payment(policy, sale, **params)

    def test_limit_calculation_is_exact_with_low_decimal_precision(self):
        policy, sale = example()
        sale = replace(sale, invoice_total=Decimal("10000"), collected=Decimal("10000"))
        with localcontext() as context:
            context.prec = 4
            payout = plan_refund_payment(policy, sale, payment_id=PAYMENT, payment_date=date(2026, 1, 4),
                                         amount=Decimal("0.01"), previously_refunded=Decimal("9999.99"))
            self.assertEqual(payout.lines[0].debit, Decimal("0.01"))
            with self.assertRaises(ValueError):
                plan_refund_payment(policy, sale, payment_id=PAYMENT, payment_date=date(2026, 1, 4),
                                    amount=Decimal("0.02"), previously_refunded=Decimal("9999.99"))


if __name__ == "__main__":
    unittest.main()
