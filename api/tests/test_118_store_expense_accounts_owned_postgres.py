"""118: reviewed store expenses from non-company mapped accounts; use the disposable PostgreSQL runner."""
from datetime import date
from decimal import Decimal
import os
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import text

import test_expense_gl_review_postgres as support


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the isolated PostgreSQL runner")
class StoreExpenseAccountTests(unittest.TestCase):
    revision_target = support.ExpenseGLReviewPostgresTests.revision_target
    session = support.ExpenseGLReviewPostgresTests.session
    approved = support.ExpenseGLReviewPostgresTests.approved
    payload = support.ExpenseGLReviewPostgresTests.payload
    draft = support.ExpenseGLReviewPostgresTests.draft

    @classmethod
    def setUpClass(cls):
        support.ExpenseGLReviewPostgresTests.setUpClass.__func__(cls)
        try:
            from alembic import command
            from alembic.config import Config
            cfg = Config(str(support.review_support.ROOT / "api" / "alembic.ini"))
            cfg.set_main_option("script_location", str(support.review_support.ROOT / "api" / "alembic"))
            if os.environ.get("DATABASE_URL") != os.environ.get("BORROWING_GL_TEST_URL"):
                raise RuntimeError("DATABASE_URL changed before migration")
            command.upgrade(cfg, "118_store_expense_accounts")
        except BaseException:
            support.ExpenseGLReviewPostgresTests.tearDownClass.__func__(cls)
            raise

    @classmethod
    def tearDownClass(cls):
        support.ExpenseGLReviewPostgresTests.tearDownClass.__func__(cls)

    def setUp(self):
        support.ExpenseGLReviewPostgresTests.setUp(self)
        with self.engine.begin() as conn:
            self.assertFalse(conn.execute(text("select is_company_account from accounts where id=:id"),
                                          {"id": self.bank}).scalar_one())
        flags = patch.dict(os.environ, {"TENALI_EXPENSE_GL_ENABLED": "true"})
        flags.start()
        self.addCleanup(flags.stop)

    def business_payment(self, **changes):
        from app.schemas.accounts import BusinessPaymentCreate
        values = dict(idempotency_key="store-rent-0001", from_account_id=self.bank, amount=Decimal("10.50"),
                      purpose="expense", payment_mode="cash", notes="Store rent",
                      transaction_date=date(2026, 1, 2), expense_ledger_account_id=self.expense_ledger)
        values.update(changes)
        with self.session() as db:
            return self.AccountsService(db).create_business_payment(str(self.company), BusinessPaymentCreate(**values))

    def test_non_company_store_account_posts_reviewed_expense(self):
        self.approved()
        with self.session() as db:
            result = self.expense_review.post_draft(db, self.draft(self.payload())["id"])
        with self.engine.begin() as conn:
            debit = conn.execute(text("""select l.debit from gl_lines l where l.company_id=:company
                and l.voucher_id=:voucher and l.account_id=:ledger"""),
                {"company": self.company, "voucher": result["voucher_id"], "ledger": self.expense_ledger}).scalar_one()
        self.assertEqual(debit, Decimal("10.50"))

    def test_store_business_payment_uses_approved_expense_ledger(self):
        self.approved()
        first = self.business_payment()
        again = self.business_payment()
        self.assertEqual(first["account_transaction"]["id"], again["account_transaction"]["id"])
        self.assertEqual(first["account_transaction"]["category"], "business_expense")
        with self.engine.begin() as conn:
            self.assertEqual(conn.execute(text("""select count(*) from expense_gl_postings p
                join account_transactions t on t.company_id=p.company_id and t.id=p.transaction_id
                where p.company_id=:company and t.cash_gl_voucher_id is not null"""),
                {"company": self.company}).scalar_one(), 1)

    def test_store_business_payment_rejects_unapproved_ledger_and_reference(self):
        self.approved()
        other = uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into gl_accounts(id,company_id,code,name,account_type)
                values(:id,:company,'MISC','Misc','expense')"""), {"id": other, "company": self.company})
        for changes in ({"expense_ledger_account_id": other}, {"reference": "BILL-1"}, {"idempotency_key": None}):
            with self.subTest(changes=changes), self.assertRaises(HTTPException) as error:
                self.business_payment(**changes)
            self.assertEqual(error.exception.status_code, 422)
        with self.engine.begin() as conn:
            self.assertEqual(conn.execute(text("select count(*) from account_transactions where company_id=:c"),
                                          {"c": self.company}).scalar_one(), 0)


if __name__ == "__main__":
    unittest.main()
