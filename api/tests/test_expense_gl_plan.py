from dataclasses import replace
from datetime import date
from decimal import Decimal
import unittest
from uuid import UUID

from app.services.expense_gl_plan import ExpenseCategorySelection, plan_expense_voucher
from app.services.manual_cash_posting_plan import LedgerAccount, MappedAccount

COMPANY, OTHER, BANK_ID, BANK_GL_ID, EXPENSE_GL_ID, SOURCE = (UUID(int=i) for i in range(1, 7))
CASH_LEDGER = LedgerAccount(BANK_GL_ID, COMPANY, "asset", True)
BANK = MappedAccount(BANK_ID, COMPANY, "bank", True, None, CASH_LEDGER)
MAPPING = ExpenseCategorySelection(
    COMPANY, "Rent", LedgerAccount(EXPENSE_GL_ID, COMPANY, "expense", True)
)


def plan(**changes):
    kwargs = dict(company_id=COMPANY, category="Rent", cash_transaction_id=SOURCE,
                  voucher_date=date(2026, 1, 2), description="Rent",
                  amount=Decimal("10.50"), cash_account=BANK, selection=MAPPING)
    kwargs.update(changes)
    return plan_expense_voucher(**kwargs)


class ExpenseGLPlanTests(unittest.TestCase):
    def test_explicit_expense_debit_and_cash_credit_with_source(self):
        voucher = plan()
        self.assertEqual(voucher.source_type, "account_transaction")
        self.assertEqual(voucher.source_id, str(SOURCE))
        self.assertEqual([(line.account_id, line.debit, line.credit) for line in voucher.lines],
                         [(EXPENSE_GL_ID, Decimal("10.50"), Decimal(0)),
                          (BANK_GL_ID, Decimal(0), Decimal("10.50"))])

    def test_no_category_guessing_or_cross_tenant_ledgers(self):
        invalid = [
            {"category": ""}, {"category": " Rent"}, {"category": "rent"},
            {"selection": None}, {"selection": replace(MAPPING, company_id=OTHER)},
            {"selection": replace(MAPPING, ledger=replace(MAPPING.ledger, company_id=OTHER))},
            {"selection": replace(MAPPING, ledger=replace(MAPPING.ledger, is_active=False))},
            {"selection": replace(MAPPING, ledger=replace(MAPPING.ledger, account_type="asset"))},
            {"selection": replace(MAPPING, ledger=replace(MAPPING.ledger, id=BANK_GL_ID))},
        ]
        for values in invalid:
            with self.subTest(values=values), self.assertRaises(ValueError):
                plan(**values)

    def test_unsupported_cash_and_amounts_rejected(self):
        for account in (replace(BANK, company_id=OTHER), replace(BANK, is_active=False),
                        replace(BANK, account_type="card"), replace(BANK, party_id=OTHER),
                        replace(BANK, ledger=replace(CASH_LEDGER, account_type="liability"))):
            with self.subTest(account=account), self.assertRaises(ValueError):
                plan(cash_account=account)
        for amount in (Decimal(0), Decimal("-1"), Decimal("NaN"), Decimal("0.001"), 1.0, True):
            with self.subTest(amount=amount), self.assertRaises(ValueError):
                plan(amount=amount)


if __name__ == "__main__":
    unittest.main()
