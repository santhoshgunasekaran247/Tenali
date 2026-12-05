from dataclasses import replace
from datetime import date
from decimal import Decimal
import unittest
from uuid import UUID

from app.services.manual_cash_posting_plan import LedgerAccount, MappedAccount, plan_manual_cash_voucher

COMPANY = UUID(int=1)
OTHER = UUID(int=2)
BANK_LEDGER = LedgerAccount(UUID(int=3), COMPANY, "asset", True)
CASH_LEDGER = LedgerAccount(UUID(int=4), COMPANY, "asset", True)
COUNTERPART = LedgerAccount(UUID(int=5), COMPANY, "expense", True)
BANK = MappedAccount(UUID(int=6), COMPANY, "bank", True, None, BANK_LEDGER)
CASH = MappedAccount(UUID(int=7), COMPANY, "cash", True, None, CASH_LEDGER)


def plan(**overrides):
    values = dict(company_id=COMPANY, source_id=UUID(int=8), voucher_date=date(2026, 1, 1),
                  description="Payment", amount=Decimal("10.50"), from_account=BANK, to_account=None,
                  counterpart=COUNTERPART)
    values.update(overrides)
    return plan_manual_cash_voucher(**values)


class CashPostingPlanTests(unittest.TestCase):
    def test_outflow_inflow_and_transfer_sides(self):
        outflow = plan()
        self.assertEqual([(line.account_id, line.debit, line.credit) for line in outflow.lines],
                         [(COUNTERPART.id, Decimal("10.50"), 0), (BANK_LEDGER.id, 0, Decimal("10.50"))])
        inflow = plan(from_account=None, to_account=BANK)
        self.assertEqual([line.account_id for line in inflow.lines], [BANK_LEDGER.id, COUNTERPART.id])
        transfer = plan(to_account=CASH, counterpart=None)
        self.assertEqual([line.account_id for line in transfer.lines], [CASH_LEDGER.id, BANK_LEDGER.id])

    def test_explicit_counterpart_and_distinct_ledgers(self):
        for kwargs in ({"from_account": None, "to_account": None}, {"counterpart": None},
                       {"to_account": CASH}, {"to_account": BANK, "counterpart": None},
                       {"counterpart": BANK_LEDGER}, {"to_account": replace(CASH, ledger=BANK_LEDGER),
                                                     "counterpart": None}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                plan(**kwargs)

    def test_rejects_cross_tenant_inactive_and_unsupported_accounts(self):
        invalid = [
            replace(BANK, company_id=OTHER), replace(BANK, is_active=False),
            replace(BANK, account_type="card"), replace(BANK, party_id=UUID(int=9)),
            replace(BANK, ledger=replace(BANK_LEDGER, company_id=OTHER)),
            replace(BANK, ledger=replace(BANK_LEDGER, is_active=False)),
            replace(BANK, ledger=replace(BANK_LEDGER, account_type="liability")),
        ]
        for account in invalid:
            with self.subTest(account=account), self.assertRaises(ValueError):
                plan(from_account=account)
        for account in (replace(COUNTERPART, company_id=OTHER), replace(COUNTERPART, is_active=False),
                        replace(COUNTERPART, account_type="unknown")):
            with self.subTest(counterpart=account), self.assertRaises(ValueError):
                plan(counterpart=account)

    def test_rejects_non_decimal_nonpositive_and_nonfinite_amounts(self):
        for amount in (Decimal(0), Decimal("-1"), Decimal("NaN"), Decimal("0.001"), 1.0, True):
            with self.subTest(amount=amount), self.assertRaises(ValueError):
                plan(amount=amount)


if __name__ == "__main__":
    unittest.main()
