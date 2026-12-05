"""Verify expense posting upgrade safety on a disposable PostgreSQL cluster."""
from datetime import date
import os
import unittest
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

import test_expense_gl_review_postgres as support


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the isolated PostgreSQL runner")
class ExpenseGLUpgradePostgresTests(unittest.TestCase):
    revision_target = support.ExpenseGLReviewPostgresTests.revision_target
    session = support.ExpenseGLReviewPostgresTests.session
    approved = support.ExpenseGLReviewPostgresTests.approved

    @classmethod
    def setUpClass(cls):
        support.ExpenseGLReviewPostgresTests.setUpClass.__func__(cls)

    @classmethod
    def tearDownClass(cls):
        support.ExpenseGLReviewPostgresTests.tearDownClass.__func__(cls)

    def setUp(self):
        support.ExpenseGLReviewPostgresTests.setUp(self)

    def test_upgrade_rejects_already_used_approved_ledger(self):
        from alembic import command
        from alembic.config import Config
        from app.schemas.general_ledger import VoucherCreate
        from app.services import general_ledger

        self.approved()
        equity = uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into gl_accounts(id,company_id,code,name,account_type)
                values(:id,:company,'OTHER','Other','equity')"""),
                {"id": equity, "company": self.company})
        with self.session() as db:
            general_ledger.post_voucher(db, self.company, VoucherCreate(
                voucher_date=date(2026, 1, 2), description="Prior manual entry",
                source_type="manual", source_id=str(uuid4()),
                lines=[{"account_id": self.expense_ledger, "debit": "10"},
                       {"account_id": equity, "credit": "10"}]))
        cfg = Config(str(support.review_support.ROOT / "api" / "alembic.ini"))
        cfg.set_main_option("script_location", str(support.review_support.ROOT / "api" / "alembic"))
        if os.environ.get("DATABASE_URL") != os.environ.get("BORROWING_GL_TEST_URL"):
            raise RuntimeError("DATABASE_URL changed before migration")
        with self.assertRaises(DBAPIError):
            command.upgrade(cfg, "081_expense_gl_posting")
        with self.engine.connect() as conn:
            self.assertEqual(conn.execute(text("select version_num from alembic_version")).scalar_one(),
                             "080_expense_gl_review")
            self.assertIsNone(conn.execute(text("select to_regclass('expense_gl_postings')")).scalar_one())

    def test_upgrade_rejects_existing_purchase_policy_overlap(self):
        from alembic import command
        from alembic.config import Config

        self.approved()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into purchase_gl_policies
                (company_id,payable_account_id,expense_account_id,reviewed_by,active)
                values(:company,:payable,:expense,:owner,true)"""),
                {"company": self.company, "payable": self.liability,
                 "expense": self.expense_ledger, "owner": self.owner})
        cfg = Config(str(support.review_support.ROOT / "api" / "alembic.ini"))
        cfg.set_main_option("script_location", str(support.review_support.ROOT / "api" / "alembic"))
        if os.environ.get("DATABASE_URL") != os.environ.get("BORROWING_GL_TEST_URL"):
            raise RuntimeError("DATABASE_URL changed before migration")
        with self.assertRaisesRegex(DBAPIError, "conflicts with an active purchase policy"):
            command.upgrade(cfg, "081_expense_gl_posting")
        with self.engine.connect() as conn:
            self.assertEqual(conn.execute(text("select version_num from alembic_version")).scalar_one(),
                             "080_expense_gl_review")
            self.assertIsNone(conn.execute(text("select to_regclass('expense_gl_postings')")).scalar_one())


if __name__ == "__main__":
    unittest.main()
