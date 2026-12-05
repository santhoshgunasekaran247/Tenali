"""Synthetic manual suspense and clearing checks on the owned test cluster."""
from datetime import date
from decimal import Decimal
import os
import unittest
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import text

import test_borrowing_gl_review_postgres as support


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the isolated PostgreSQL runner")
class SuspenseClearingOwnedPostgresTests(unittest.TestCase):
    revision_target = "084_purchase_gl_payments"
    session = support.BorrowingGLReviewPostgresTests.session

    @classmethod
    def setUpClass(cls):
        support.BorrowingGLReviewPostgresTests.setUpClass.__func__(cls)

    @classmethod
    def tearDownClass(cls):
        support.BorrowingGLReviewPostgresTests.tearDownClass.__func__(cls)

    def setUp(self):
        support.BorrowingGLReviewPostgresTests.setUp(self)

    def test_suspense_and_clearing_settle_and_reconcile_by_day(self):
        from app.schemas.general_ledger import LedgerAccountCreate, LedgerLine, VoucherCreate
        from app.services import general_ledger, general_ledger_interface

        with self.session() as db:
            accounts = {}
            for code, name, kind in (
                ("BANK", "Bank", "asset"),
                ("CLEAR", "Payment clearing", "asset"),
                ("SUSP", "Unclassified receipt", "liability"),
                ("SALES", "Sales income", "income"),
                ("RENT", "Rent expense", "expense"),
            ):
                accounts[code] = general_ledger.create_account(
                    db, self.company, LedgerAccountCreate(code=code, name=name, account_type=kind))["id"]

            def post(day, debit, credit, amount):
                return general_ledger.post_voucher(db, self.company, VoucherCreate(
                    voucher_date=date(2026, 1, day), description="Synthetic reviewed manual entry",
                    source_type="manual", source_id=str(uuid4()),
                    lines=[LedgerLine(account_id=accounts[debit], debit=amount),
                           LedgerLine(account_id=accounts[credit], credit=amount)]))

            cases = (
                (1, "BANK", "SUSP", "100", "100", "100", "0"),
                (2, "SUSP", "SALES", "100", "100", "0", "100"),
                (3, "CLEAR", "BANK", "30", "100", "0", "100"),
                (4, "RENT", "CLEAR", "30", "70", "0", "70"),
            )
            for day, debit, credit, amount, assets, liabilities, earnings in cases:
                post(day, debit, credit, amount)
                sheet = general_ledger_interface.balance_sheet(db, str(self.company), date(2026, 1, day))
                trial = general_ledger_interface.trial_balance(db, str(self.company), date(2026, 1, day))
                self.assertEqual((sheet["asset_total"], sheet["liability_total"], sheet["unclosed_earnings"]),
                                 (Decimal(assets), Decimal(liabilities), Decimal(earnings)))
                self.assertEqual(sheet["asset_total"], sheet["liabilities_and_equity"])
                self.assertEqual(trial["debit_total"], trial["credit_total"])

            trial = general_ledger_interface.trial_balance(db, str(self.company), date(2026, 1, 4))
            balances = {row["code"]: (row["debit_balance"], row["credit_balance"]) for row in trial["items"]}
            self.assertEqual(balances["SUSP"], (Decimal(0), Decimal(0)))
            self.assertEqual(balances["CLEAR"], (Decimal(0), Decimal(0)))
            profit = general_ledger_interface.profit_and_loss(
                db, str(self.company), date(2026, 1, 1), date(2026, 1, 31))
            self.assertEqual((profit["income_total"], profit["expense_total"], profit["net_income"]),
                             (Decimal("100"), Decimal("30"), Decimal("70")))
            db.execute(text("""insert into accounting_period_locks(company_id,period_start,period_end,is_active)
                values(:company,'2026-01-05','2026-01-05',true)"""), {"company": self.company})
            with self.assertRaises(HTTPException) as error:
                post(5, "RENT", "BANK", "1")
            self.assertEqual(error.exception.status_code, 422)

        with self.session(self.other) as db:
            trial = general_ledger_interface.trial_balance(db, str(self.other), date(2026, 1, 31))
            self.assertEqual((trial["debit_total"], trial["credit_total"]), (Decimal(0), Decimal(0)))
