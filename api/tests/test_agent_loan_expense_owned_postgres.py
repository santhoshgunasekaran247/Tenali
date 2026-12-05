"""Focused borrowing/lending and reviewed-expense integration test on an owned cluster."""
from datetime import date
from decimal import Decimal
import os
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import text

import test_borrowing_gl_postgres as borrowing_support
import test_purchase_payment_gl_mixed_regression_postgres as mixed_harness


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Run with run_borrowing_gl_isolated.py")
class AgentLoanExpenseOwnedPostgresTests(unittest.TestCase):
    session = borrowing_support.BorrowingGLPostingPostgresTests.session
    payload = borrowing_support.BorrowingGLPostingPostgresTests.payload
    create = borrowing_support.BorrowingGLPostingPostgresTests.create
    transaction_id = borrowing_support.BorrowingGLPostingPostgresTests.transaction_id

    @classmethod
    def setUpClass(cls):
        mixed_harness.Migration084MixedRegressionTests.setUpClass.__func__(cls)
        try:
            from app.api.routes.expense_gl_review import CategoryReviewInput, DraftReviewInput
            from app.services import expense_gl_review, general_ledger

            cls.CategoryReviewInput = CategoryReviewInput
            cls.DraftReviewInput = DraftReviewInput
            cls.expense_review = expense_gl_review
            cls.general_ledger = general_ledger
        except BaseException:
            mixed_harness.Migration084MixedRegressionTests.tearDownClass.__func__(cls)
            raise

    @classmethod
    def tearDownClass(cls):
        mixed_harness.Migration084MixedRegressionTests.tearDownClass.__func__(cls)

    def setUp(self):
        borrowing_support.BorrowingGLPostingPostgresTests.setUp(self)
        self.expense_ledger = uuid4()
        flags = patch.dict(os.environ, {
            "TENALI_EXPENSE_GL_REVIEW_ENABLED": "true",
            "TENALI_EXPENSE_GL_TEST_COMPANY_IDS": str(self.company),
            "TENALI_EXPENSE_GL_ENABLED": "true",
        })
        flags.start()
        self.addCleanup(flags.stop)
        with self.engine.begin() as conn:
            conn.execute(text("update accounts set is_company_account=true where id=:id"), {"id": self.bank})
            conn.execute(text("""insert into gl_accounts(id,company_id,code,name,account_type)
                values(:id,:company,'RENT','Reviewed rent','expense')"""),
                {"id": self.expense_ledger, "company": self.company})
            conn.execute(text("""insert into expense_gl_test_allowlist(company_id,reason)
                values(:company,'Disposable owned-cluster integration test')"""), {"company": self.company})

    def reviewed_expense(self):
        with self.session() as db:
            review = self.expense_review.review_category(db, self.CategoryReviewInput(
                category="Rent", ledger_account_id=self.expense_ledger, notes="Reviewed integration category"))
            approved = self.expense_review.approve_category(db, review["id"])
        self.assertEqual(approved["state"], "review_only")
        with self.session() as db:
            draft = self.expense_review.review_draft(db, self.DraftReviewInput(
                category="Rent", account_id=self.bank, amount=Decimal("10.50"),
                expense_date=date(2026, 1, 2), description="Rent",
                zero_tax_confirmation="ZERO TAX", idempotency_key=str(uuid4())))
        self.assertEqual(draft["state"], "review_only")
        return draft

    def transaction_lines(self, transaction_id):
        with self.engine.connect() as conn:
            return conn.execute(text("""select l.account_id,l.debit,l.credit
                from account_transactions t
                join gl_lines l on l.company_id=t.company_id and l.voucher_id=t.cash_gl_voucher_id
                where t.company_id=:company and t.id=:transaction order by l.line_no"""),
                {"company": self.company, "transaction": transaction_id}).all()

    def test_borrow_lend_reviewed_expense_isolation_reversal_and_reports(self):
        from app.schemas.accounts import TransactionReverseCreate

        borrowed = self.create(self.payload("borrow", "100", transaction_date=date(2026, 1, 1)))
        lent = self.create(self.payload("lend", "40", transaction_date=date(2026, 1, 2)))
        borrowed_transaction = self.transaction_id(borrowed["id"])
        lent_transaction = self.transaction_id(lent["id"])
        draft = self.reviewed_expense()
        with self.session() as db:
            posted = self.expense_review.post_draft(db, draft["id"])

        self.assertEqual(self.transaction_lines(borrowed_transaction), [
            (self.cash_ledger, Decimal("100"), Decimal(0)),
            (self.liability, Decimal(0), Decimal("100")),
        ])
        self.assertEqual(self.transaction_lines(lent_transaction), [
            (self.asset, Decimal("40"), Decimal(0)),
            (self.cash_ledger, Decimal(0), Decimal("40")),
        ])
        self.assertEqual(self.transaction_lines(posted["transaction_id"]), [
            (self.expense_ledger, Decimal("10.50"), Decimal(0)),
            (self.cash_ledger, Decimal(0), Decimal("10.50")),
        ])

        with self.session() as db:
            sheet = self.general_ledger.balance_sheet(db, self.company, date(2026, 1, 2))
            pnl = self.general_ledger.profit_and_loss(
                db, self.company, date(2026, 1, 1), date(2026, 1, 2))
            self.assertEqual((sheet["asset_total"], sheet["liabilities_and_equity"],
                              sheet["unclosed_earnings"]), (Decimal("89.50"), Decimal("89.50"),
                                                            Decimal("-10.50")))
            self.assertEqual(pnl["net_income"], Decimal("-10.50"))

        with self.session(self.other) as db:
            for table in ("borrowings", "expense_gl_draft_reviews", "expense_gl_postings",
                          "account_transactions", "gl_vouchers"):
                self.assertEqual(db.execute(text(f"select count(*) from {table}")).scalar_one(), 0, table)
            with self.assertRaises(HTTPException):
                self.expense_review.post_draft(db, draft["id"])

        with self.session() as db:
            reversal = self.AccountsService(db).reverse_transaction(
                str(posted["transaction_id"]), str(self.company),
                TransactionReverseCreate(transaction_date=date(2026, 1, 3)), commit=False)
        reversal_transaction = reversal["reversal_transaction"]["id"]
        self.assertEqual(self.transaction_lines(reversal_transaction), [
            (self.expense_ledger, Decimal(0), Decimal("10.50")),
            (self.cash_ledger, Decimal("10.50"), Decimal(0)),
        ])
        with self.session() as db:
            sheet = self.general_ledger.balance_sheet(db, self.company, date(2026, 1, 3))
            pnl = self.general_ledger.profit_and_loss(
                db, self.company, date(2026, 1, 1), date(2026, 1, 3))
            self.assertEqual((sheet["asset_total"], sheet["liabilities_and_equity"],
                              sheet["unclosed_earnings"]), (Decimal("100"), Decimal("100"), Decimal(0)))
            self.assertEqual(pnl["net_income"], Decimal(0))


if __name__ == "__main__":
    unittest.main()
