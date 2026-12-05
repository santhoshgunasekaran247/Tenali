import unittest
from datetime import date
from decimal import Decimal
from unittest.mock import patch

from app.services import general_ledger_interface as gli


def _row(account_id, kind, debit, credit):
    return {"id": account_id, "code": account_id, "name": account_id, "account_type": kind,
            "account_group": None, "debit": Decimal(debit), "credit": Decimal(credit)}


ACCOUNTS = (("cash", "asset"), ("sales", "income"), ("rent", "expense"))
WINDOWS = {
    # Up to 31 Mar 2026: cash 1000 Dr, sales 1500 Cr, rent 500 Dr -> earlier profit 1000.
    (date(2026, 3, 31), None): {"cash": (1000, 0), "sales": (0, 1500), "rent": (500, 0)},
    # 1-30 Apr 2026.
    (date(2026, 4, 30), date(2026, 4, 1)): {"cash": (200, 0), "sales": (0, 200)},
    # 1-31 May 2026.
    (date(2026, 5, 31), date(2026, 5, 1)): {"cash": (100, 0), "sales": (0, 100)},
}


def fake_balances(db, company_id, end, start=None, *, all_posted=False):
    values = WINDOWS[(end, start)]
    return [_row(account, kind, *values.get(account, (0, 0))) for account, kind in ACCOUNTS], {}


class PeriodTrialBalanceTest(unittest.TestCase):
    @patch.object(gli, "_balances_with_scope", side_effect=fake_balances)
    def test_income_and_expense_restart_each_financial_year(self, _):
        report = gli.period_trial_balance(None, "c", date(2026, 5, 1), date(2026, 5, 31), all_posted=True)
        items = {item["id"]: item for item in report["items"]}
        self.assertEqual(items["cash"]["opening"], Decimal(1200))
        self.assertEqual(items["cash"]["closing"], Decimal(1300))
        self.assertEqual(items["sales"]["opening"], Decimal(-200))
        self.assertEqual(items["sales"]["closing"], Decimal(-300))
        self.assertEqual(items["rent"]["opening"], Decimal(0))
        self.assertEqual(items[gli.EARLIER_PROFIT_ID]["opening_credit"], Decimal(1000))
        self.assertEqual(report["opening_debit_total"], report["opening_credit_total"])
        self.assertEqual(report["closing_debit_total"], Decimal(1300))
        self.assertEqual(report["closing_credit_total"], Decimal(1300))

    def test_financial_year_start(self):
        self.assertEqual(gli.financial_year_start(date(2027, 3, 31)), date(2026, 4, 1))
        self.assertEqual(gli.financial_year_start(date(2026, 4, 1)), date(2026, 4, 1))


if __name__ == "__main__":
    unittest.main()
