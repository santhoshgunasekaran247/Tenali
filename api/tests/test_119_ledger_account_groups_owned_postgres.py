"""119: Tally-style ledger groups; use the disposable PostgreSQL runner."""
from datetime import date
import os
import unittest
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

import test_expense_gl_review_postgres as support


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the isolated PostgreSQL runner")
class LedgerAccountGroupTests(unittest.TestCase):
    revision_target = support.ExpenseGLReviewPostgresTests.revision_target
    session = support.ExpenseGLReviewPostgresTests.session

    @classmethod
    def setUpClass(cls):
        support.ExpenseGLReviewPostgresTests.setUpClass.__func__(cls)
        try:
            cls.upgrade("118_store_expense_accounts")
        except BaseException:
            support.ExpenseGLReviewPostgresTests.tearDownClass.__func__(cls)
            raise

    @staticmethod
    def upgrade(revision):
        from alembic import command
        from alembic.config import Config
        cfg = Config(str(support.review_support.ROOT / "api" / "alembic.ini"))
        cfg.set_main_option("script_location", str(support.review_support.ROOT / "api" / "alembic"))
        if os.environ.get("DATABASE_URL") != os.environ.get("BORROWING_GL_TEST_URL"):
            raise RuntimeError("DATABASE_URL changed before migration")
        command.upgrade(cfg, revision)

    @classmethod
    def tearDownClass(cls):
        support.ExpenseGLReviewPostgresTests.tearDownClass.__func__(cls)

    def setUp(self):
        support.ExpenseGLReviewPostgresTests.setUp(self)

    def group(self, account_id):
        with self.engine.connect() as conn:
            return conn.execute(text("select account_group from gl_accounts where id=:id"),
                                {"id": account_id}).scalar_one()

    def test_backfill_defaults_edits_and_reports(self):
        from app.schemas.general_ledger import LedgerAccountCreate, LedgerAccountUpdate
        from app.services import general_ledger

        with self.engine.begin() as conn:
            conn.execute(text("""update gl_accounts set name='Main current account' where id=:id"""),
                         {"id": self.cash_ledger})
        self.upgrade("119_ledger_account_groups")
        # Mapping wins over the name: a mapped bank ledger is a bank account even without "bank" in its name.
        self.assertEqual(self.group(self.cash_ledger), "bank_accounts")
        self.assertEqual(self.group(self.asset), "loans_and_advances")
        self.assertEqual(self.group(self.liability), "unsecured_loans")
        self.assertEqual(self.group(self.expense_ledger), "indirect_expenses")

        with self.session() as db:
            furniture = general_ledger.create_account(db, self.company, LedgerAccountCreate(
                code="FA-1", name="Shop furniture", account_type="asset"))
            capital = general_ledger.create_account(db, self.company, LedgerAccountCreate(
                code="CAP", name="Owner", account_type="equity", account_group="capital_account"))
        self.assertEqual(furniture["account_group"], "fixed_assets")
        self.assertEqual(capital["account_group"], "capital_account")

        with self.assertRaises(ValueError):
            LedgerAccountCreate(code="X", name="X", account_type="asset", account_group="sundry_creditors")
        with self.assertRaises(DBAPIError), self.engine.begin() as conn:
            conn.execute(text("""insert into gl_accounts(id,company_id,code,name,account_type,account_group)
                values(:id,:company,'BAD','Bad','income','bank_accounts')"""), {"id": uuid4(), "company": self.company})

        with self.session() as db:
            moved = general_ledger.update_account(db, self.company, furniture["id"], LedgerAccountUpdate(
                name="Fixtures", account_group="deposits"))
            with self.assertRaises(HTTPException) as error:
                general_ledger.update_account(db, self.company, furniture["id"], LedgerAccountUpdate(
                    account_group="sales_accounts"))
        self.assertEqual((moved["name"], moved["account_group"], moved["code"]), ("Fixtures", "deposits", "FA-1"))
        self.assertEqual(error.exception.status_code, 422)

        with self.session() as db:
            accounts = {row["code"]: row for row in general_ledger.list_accounts(db, self.company)}
            sheet = general_ledger.balance_sheet(db, self.company, date(2026, 1, 31))
        self.assertEqual(accounts["CAP"]["account_group"], "capital_account")
        self.assertIn("deposits", {row["account_group"] for row in sheet["asset"]})
        self.assertIn("group_totals", sheet)


if __name__ == "__main__":
    unittest.main()
