"""Verify expense GL stays unavailable on an isolated PostgreSQL cluster."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from decimal import Decimal
import os
from threading import Barrier
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

import test_borrowing_gl_postgres as posting_support
import test_borrowing_gl_review_postgres as review_support


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the isolated PostgreSQL runner")
class ExpenseGLUnavailablePostgresTests(unittest.TestCase):
    revision_target = "078_borrowing_gl_posting"
    session = review_support.BorrowingGLReviewPostgresTests.session

    @classmethod
    def setUpClass(cls):
        posting_support.BorrowingGLPostingPostgresTests.setUpClass.__func__(cls)
        try:
            cls.preexisting_company, cls.preexisting_expense = uuid4(), uuid4()
            with cls.engine.begin() as conn:
                conn.execute(text("insert into companies(id,company_name) values(:id,'Pre-079 tenant')"),
                             {"id": cls.preexisting_company})
                conn.execute(text("update companies set cash_gl_active=true where id=:id"),
                             {"id": cls.preexisting_company})
                conn.execute(text("""insert into expenses(id,company_id,expense_category,amount)
                    values(:id,:company,'Rent',10)"""),
                    {"id": cls.preexisting_expense, "company": cls.preexisting_company})
            from alembic import command
            from alembic.config import Config
            cfg = Config(str(review_support.ROOT / "api" / "alembic.ini"))
            cfg.set_main_option("script_location", str(review_support.ROOT / "api" / "alembic"))
            if os.environ.get("DATABASE_URL") != os.environ.get("BORROWING_GL_TEST_URL"):
                raise RuntimeError("DATABASE_URL changed before migration")
            command.upgrade(cfg, "079_expense_gl_fence")
        except BaseException:
            posting_support.BorrowingGLPostingPostgresTests.tearDownClass.__func__(cls)
            raise

    @classmethod
    def tearDownClass(cls):
        posting_support.BorrowingGLPostingPostgresTests.tearDownClass.__func__(cls)

    def setUp(self):
        posting_support.BorrowingGLPostingPostgresTests.setUp(self)

    def test_existing_manual_cash_posting_and_reversal_still_work(self):
        posting_support.BorrowingGLPostingPostgresTests.test_manual_cash_posting_and_reversal_still_work(self)

    def test_expense_table_fenced_when_active_but_legacy_off_path_works(self):
        expense = uuid4()
        with patch.dict(os.environ, {"TENALI_CASH_GL_ENABLED": ""}):
            with self.assertRaises(DBAPIError), self.session() as db:
                db.execute(text("""insert into expenses
                    (id,company_id,expense_category,amount,expense_date,account_id)
                    values(:id,:company,'Rent',10,:day,:account)"""),
                    {"id": expense, "company": self.company, "account": self.bank, "day": date(2026, 1, 2)})
        with self.session(self.other) as db:
            db.execute(text("""insert into expenses (id,company_id,expense_category,amount)
                values(:id,:company,'Rent',10)"""), {"id": expense, "company": self.other})
            db.execute(text("update expenses set description='Legacy update' where id=:id"), {"id": expense})
            self.assertEqual(db.execute(text("select count(*) from expenses where id=:id"),
                                        {"id": expense}).scalar_one(), 1)
        with self.session() as db:
            self.assertEqual(db.execute(text("select count(*) from expenses where id=:id"),
                                        {"id": expense}).scalar_one(), 0)
            self.assertEqual(db.execute(text("select count(*) from account_transactions")).scalar_one(), 0)
            self.assertEqual(db.execute(text("select count(*) from gl_vouchers")).scalar_one(), 0)

    def test_cash_activation_rejects_existing_expenses(self):
        with self.engine.begin() as conn:
            conn.execute(text("""insert into expenses(company_id,expense_category,amount)
                values(:company,'Rent',10)"""), {"company": self.other})
        with self.assertRaises(DBAPIError), self.engine.begin() as conn:
            conn.execute(text("update companies set cash_gl_active=true where id=:id"), {"id": self.other})
        with self.engine.connect() as conn:
            self.assertFalse(conn.execute(text("select cash_gl_active from companies where id=:id"),
                                          {"id": self.other}).scalar_one())

    def test_preexisting_unlinked_expenses_cannot_be_modified_or_deleted(self):
        for statement in ("update expenses set amount=20 where id=:id",
                          "delete from expenses where id=:id"):
            with self.subTest(statement=statement), self.assertRaises(DBAPIError), self.engine.begin() as conn:
                conn.execute(text(statement), {"id": self.preexisting_expense})
        with self.engine.connect() as conn:
            self.assertEqual(conn.execute(text("select amount from expenses where id=:id"),
                                          {"id": self.preexisting_expense}).scalar_one(), Decimal("10"))

    def test_expense_and_activation_are_serialized(self):
        def activate():
            try:
                with self.engine.begin() as conn:
                    conn.execute(text("update companies set cash_gl_active=true where id=:id"), {"id": self.other})
            except DBAPIError:
                return "blocked"
            return "activated"

        with ThreadPoolExecutor(max_workers=1) as pool:
            with self.session(self.other) as db:
                db.execute(text("""insert into expenses(company_id,expense_category,amount)
                    values(:company,'Rent',10)"""), {"company": self.other})
                future = pool.submit(activate)
                time.sleep(0.2)
                self.assertFalse(future.done())
            self.assertEqual(future.result(timeout=10), "blocked")
        with self.engine.connect() as conn:
            self.assertFalse(conn.execute(text("select cash_gl_active from companies where id=:id"),
                                          {"id": self.other}).scalar_one())

    def test_expense_waits_for_activation_then_rolls_back(self):
        def expense():
            try:
                with self.session(self.other) as db:
                    db.execute(text("""insert into expenses(company_id,expense_category,amount)
                        values(:company,'Rent',10)"""), {"company": self.other})
            except DBAPIError:
                return "blocked"
            return "inserted"

        with ThreadPoolExecutor(max_workers=1) as pool:
            with self.engine.begin() as conn:
                conn.execute(text("update companies set cash_gl_active=true where id=:id"), {"id": self.other})
                future = pool.submit(expense)
                time.sleep(0.2)
                self.assertFalse(future.done())
            self.assertEqual(future.result(timeout=10), "blocked")
        with self.engine.connect() as conn:
            self.assertEqual(conn.execute(text("select count(*) from expenses where company_id=:id"),
                                          {"id": self.other}).scalar_one(), 0)

    def test_legacy_business_expense_is_blocked_even_when_flags_change(self):
        from app.schemas.accounts import BusinessPaymentCreate
        payload = BusinessPaymentCreate(from_account_id=self.bank, amount=Decimal("10"),
                                        purpose="expense", transaction_date=date(2026, 1, 2))
        for flags, status in (({}, 422), ({"TENALI_CASH_GL_ENABLED": "", "TENALI_BORROWING_GL_ENABLED": ""}, 503)):
            with self.subTest(flags=flags), patch.dict(os.environ, flags):
                with self.assertRaises(HTTPException) as error, self.session() as db:
                    self.AccountsService(db).create_business_payment(str(self.company), payload, commit=False)
                self.assertEqual(error.exception.status_code, status)
        with self.session() as db:
            self.assertEqual(db.execute(text("select count(*) from account_transactions")).scalar_one(), 0)

    def test_direct_expense_cash_source_and_forged_reversal_are_rejected(self):
        for source in ("expense", "reversal"):
            with self.subTest(source=source), patch.dict(os.environ, {"TENALI_CASH_GL_ENABLED": ""}):
                with self.assertRaises(DBAPIError), self.session() as db:
                    db.execute(text("""insert into account_transactions
                        (company_id,from_account_id,amount,transaction_date,source_type,source_id)
                        values(:company,:account,10,:day,:source,:id)"""),
                        {"company": self.company, "account": self.bank, "day": date(2026, 1, 2),
                         "source": source, "id": uuid4()})
        with self.session() as db:
            self.assertEqual(db.execute(text("select count(*) from account_transactions")).scalar_one(), 0)
            self.assertEqual(db.execute(text("select count(*) from gl_vouchers")).scalar_one(), 0)

    def test_concurrent_unsupported_expense_sources_both_roll_back(self):
        gate = Barrier(2, timeout=15)

        def attempt(_):
            gate.wait()
            try:
                with self.session() as db:
                    db.execute(text("""insert into account_transactions
                        (company_id,from_account_id,amount,transaction_date,source_type,source_id)
                        values(:company,:account,10,:day,'expense',:id)"""),
                        {"company": self.company, "account": self.bank, "day": date(2026, 1, 2), "id": uuid4()})
            except DBAPIError:
                return "blocked"
            return "accepted"

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(list(pool.map(attempt, range(2))), ["blocked", "blocked"])
        with self.session() as db:
            self.assertEqual(db.execute(text("select count(*) from account_transactions")).scalar_one(), 0)
            self.assertEqual(db.execute(text("select count(*) from gl_vouchers")).scalar_one(), 0)
