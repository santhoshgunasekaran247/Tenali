import unittest
from dataclasses import replace
from datetime import date
from decimal import Decimal, localcontext
from uuid import UUID

from app.services.purchase_gst_plan import (
    GstPolicy, GstPurchase, GstReview, ServiceLine, plan_service_purchase,
)
from app.services.sales_gl_plan import Account

COMPANY, PAYABLE, EXPENSE, CGST, SGST, IGST, PURCHASE, REVIEWER = (UUID(int=i) for i in range(1, 9))


def example():
    policy = GstPolicy(
        COMPANY, Account(PAYABLE, COMPANY, "liability", True), Account(EXPENSE, COMPANY, "expense", True),
        Account(CGST, COMPANY, "asset", True), Account(SGST, COMPANY, "asset", True),
        Account(IGST, COMPANY, "asset", True), REVIEWER)
    review = GstReview("recoverable_input_tax", Decimal("9"), Decimal("9"), Decimal("0"), REVIEWER)
    purchase = GstPurchase(
        PURCHASE, COMPANY, date(2026, 1, 1), Decimal("100"), Decimal("18"), Decimal("118"),
        Decimal("0"), True, "POSTED", True, (ServiceLine(Decimal("100"), Decimal("18"), True),), review)
    return policy, purchase


class PurchaseGstPlanTests(unittest.TestCase):
    def test_registered_recoverable_components_post_to_separate_input_accounts(self):
        policy, purchase = example()
        voucher = plan_service_purchase(policy, purchase)
        self.assertEqual((voucher.source_type, voucher.source_id), ("purchase_service_gst", str(PURCHASE)))
        self.assertEqual([(line.account_id, line.debit, line.credit) for line in voucher.lines], [
            (EXPENSE, Decimal("100"), Decimal("0")), (CGST, Decimal("9"), Decimal("0")),
            (SGST, Decimal("9"), Decimal("0")), (PAYABLE, Decimal("0"), Decimal("118"))])
        igst_review = replace(purchase.review, cgst=Decimal("0"), sgst=Decimal("0"), igst=Decimal("18"))
        interstate = plan_service_purchase(policy, replace(purchase, review=igst_review))
        self.assertEqual([(line.account_id, line.debit, line.credit) for line in interstate.lines], [
            (EXPENSE, Decimal("100"), Decimal("0")), (IGST, Decimal("18"), Decimal("0")),
            (PAYABLE, Decimal("0"), Decimal("118"))])

    def test_unregistered_business_can_expense_reviewed_nonrecoverable_tax(self):
        policy, purchase = example()
        purchase = replace(purchase, gst_registered=False,
                           review=replace(purchase.review, treatment="nonrecoverable_cost"))
        voucher = plan_service_purchase(policy, purchase)
        self.assertEqual([(line.account_id, line.debit, line.credit) for line in voucher.lines], [
            (EXPENSE, Decimal("118"), Decimal("0")), (PAYABLE, Decimal("0"), Decimal("118"))])
        registered = replace(purchase, gst_registered=True)
        without_input_accounts = replace(policy, cgst_input=None, sgst_input=None, igst_input=None)
        self.assertEqual(plan_service_purchase(without_input_accounts, registered), voucher)
        with self.assertRaisesRegex(ValueError, "registered business"):
            plan_service_purchase(policy, replace(purchase, review=replace(
                purchase.review, treatment="recoverable_input_tax")))

    def test_rejects_missing_or_unsafe_mappings(self):
        policy, purchase = example()
        invalid = (
            replace(policy, company_id=UUID(int=99)),
            replace(policy, reviewed_by=UUID(int=0)),
            replace(policy, payable=replace(policy.payable, company_id=UUID(int=99))),
            replace(policy, expense=replace(policy.expense, account_type="asset")),
            replace(policy, cgst_input=replace(policy.cgst_input, active=False)),
            replace(policy, sgst_input=replace(policy.sgst_input, id=CGST)),
            replace(policy, cgst_input=None),
        )
        for item in invalid:
            with self.subTest(policy=item), self.assertRaises(ValueError):
                plan_service_purchase(item, purchase)
        plan_service_purchase(replace(policy, igst_input=None), purchase)

    def test_rejects_unreviewed_paid_stock_or_mismatched_purchase(self):
        policy, purchase = example()
        invalid = (
            replace(purchase, company_id=UUID(int=99)),
            replace(purchase, review=None),
            replace(purchase, review=replace(purchase.review, reviewed_by=UUID(int=0))),
            replace(purchase, review=replace(purchase.review, treatment="unknown")),
            replace(purchase, review=replace(purchase.review, cgst=Decimal("8"))),
            replace(purchase, total=Decimal("117")),
            replace(purchase, gst_total=Decimal("17")),
            replace(purchase, amount_paid=Decimal("1")),
            replace(purchase, payment_history_clear=False),
            replace(purchase, gst_registered=None),
            replace(purchase, status="CANCELLED"),
            replace(purchase, lines=()),
            replace(purchase, lines=(replace(purchase.lines[0], product_id=UUID(int=99)),)),
            replace(purchase, lines=(replace(purchase.lines[0], service_attested=False),)),
            replace(purchase, lines=(replace(purchase.lines[0], taxable=Decimal("99")),)),
            replace(purchase, lines=(replace(purchase.lines[0], gst=Decimal("17")),)),
            replace(purchase, subtotal=Decimal("100.001")),
            replace(purchase, total=Decimal("NaN")),
            replace(purchase, total=118.0),
        )
        for item in invalid:
            with self.subTest(purchase=item), self.assertRaises(ValueError):
                plan_service_purchase(policy, item)

    def test_line_limit_and_decimal_precision(self):
        policy, purchase = example()
        line = ServiceLine(Decimal("5000"), Decimal("900"), True)
        purchase = replace(purchase, subtotal=Decimal("1000000"), gst_total=Decimal("180000"),
                           total=Decimal("1180000"), lines=(line,) * 200,
                           review=replace(purchase.review, cgst=Decimal("90000"), sgst=Decimal("90000")))
        with localcontext() as context:
            context.prec = 4
            voucher = plan_service_purchase(policy, purchase)
            self.assertEqual(voucher.lines[-1].credit, Decimal("1180000"))
            with self.assertRaises(ValueError):
                plan_service_purchase(policy, replace(purchase, lines=purchase.lines + (line,)))


if __name__ == "__main__":
    unittest.main()
