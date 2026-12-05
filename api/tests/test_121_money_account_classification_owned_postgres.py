"""121: money account classification and automatic ledger links; use the disposable PostgreSQL runner."""
import os
import unittest
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

import test_expense_gl_review_postgres as support


def _upgrade(revision):
    from alembic import command
    from alembic.config import Config
    cfg = Config(str(support.review_support.ROOT / "api" / "alembic.ini"))
    cfg.set_main_option("script_location", str(support.review_support.ROOT / "api" / "alembic"))
    if os.environ.get("DATABASE_URL") != os.environ.get("BORROWING_GL_TEST_URL"):
        raise RuntimeError("DATABASE_URL changed before migration")
    command.upgrade(cfg, revision)


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the isolated PostgreSQL runner")
class MoneyAccountClassificationTests(unittest.TestCase):
    revision_target = support.ExpenseGLReviewPostgresTests.revision_target
    session = support.ExpenseGLReviewPostgresTests.session
    upgrade = staticmethod(_upgrade)

    @classmethod
    def setUpClass(cls):
        support.ExpenseGLReviewPostgresTests.setUpClass.__func__(cls)
        try:
            cls.upgrade("120_product_sale_returns")
        except BaseException:
            support.ExpenseGLReviewPostgresTests.tearDownClass.__func__(cls)
            raise

    @classmethod
    def tearDownClass(cls):
        support.ExpenseGLReviewPostgresTests.tearDownClass.__func__(cls)

    def setUp(self):
        support.ExpenseGLReviewPostgresTests.setUp(self)

    def account(self, conn, kind, opening=0):
        return conn.execute(text("""insert into accounts(company_id,nickname,account_type,opening_balance)
            values(:company,:name,:kind,:opening) returning id"""),
            {"company": self.company, "name": f"{kind} {uuid4().hex[:6]}", "kind": kind, "opening": opening}).scalar_one()

    def test_classifies_links_and_guards(self):
        with self.engine.begin() as conn:
            legacy_upi = self.account(conn, "upi")
        self.upgrade("121_money_account_classification")
        with self.engine.begin() as conn:
            row = conn.execute(text("select account_type,payment_channel from accounts where id=:id"),
                               {"id": legacy_upi}).one()
            self.assertEqual(tuple(row), ("bank", "upi"))

            card = self.account(conn, "card")
            self.assertEqual(tuple(conn.execute(text("select account_type,payment_channel from accounts where id=:id"),
                                                {"id": card}).one()), ("bank", "card"))
            ledger = conn.execute(text("select link_money_account_ledger(:company,:id)"),
                                  {"company": self.company, "id": card}).scalar_one()
            group, name = conn.execute(text("select account_group,name from gl_accounts where id=:id"),
                                       {"id": ledger}).one()
            self.assertEqual(group, "current_assets")
            self.assertIn("card payments to be received", name)
            self.assertEqual(conn.execute(text("select link_money_account_ledger(:company,:id)"),
                                          {"company": self.company, "id": card}).scalar_one(), ledger)

            cash = self.account(conn, "cash")
            cash_ledger = conn.execute(text("select link_money_account_ledger(:company,:id)"),
                                       {"company": self.company, "id": cash}).scalar_one()
            self.assertEqual(conn.execute(text("select account_group from gl_accounts where id=:id"),
                                          {"id": cash_ledger}).scalar_one(), "cash_in_hand")

            funded = self.account(conn, "bank", 100)
            self.assertIsNone(conn.execute(text("select link_money_account_ledger(:company,:id)"),
                                           {"company": self.company, "id": funded}).scalar_one())

        with self.engine.begin() as conn:
            conn.execute(text("update accounts set payment_channel='cash' where id=:id"), {"id": legacy_upi})
            self.assertEqual(conn.execute(text("select payment_channel from accounts where id=:id"),
                                          {"id": legacy_upi}).scalar_one(), "bank")
        with self.assertRaises(DBAPIError), self.engine.begin() as conn:
            conn.execute(text("insert into accounts(company_id,nickname,account_type,payment_channel) "
                              "values(:company,'bad','bank','telepathy')"), {"company": self.company})

        with self.engine.connect() as conn:
            check = conn.execute(text("""select pg_get_constraintdef(oid) from pg_constraint
                where conname='products_own_use_not_listed'""")).scalar_one()
        self.assertIn("for_sale", check)


if __name__ == "__main__":
    unittest.main()
