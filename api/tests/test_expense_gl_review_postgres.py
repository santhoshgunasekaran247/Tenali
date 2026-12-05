"""Expense review prerequisites on an isolated PostgreSQL cluster; never posts."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from decimal import Decimal
import os
from threading import Barrier
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

import test_borrowing_gl_postgres as posting_support
import test_borrowing_gl_review_postgres as review_support


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the isolated PostgreSQL runner")
class ExpenseGLReviewPostgresTests(unittest.TestCase):
    revision_target = "078_borrowing_gl_posting"
    session = review_support.BorrowingGLReviewPostgresTests.session

    @classmethod
    def setUpClass(cls):
        posting_support.BorrowingGLPostingPostgresTests.setUpClass.__func__(cls)
        try:
            from alembic import command
            from alembic.config import Config
            cfg = Config(str(review_support.ROOT / "api" / "alembic.ini"))
            cfg.set_main_option("script_location", str(review_support.ROOT / "api" / "alembic"))
            if os.environ.get("DATABASE_URL") != os.environ.get("BORROWING_GL_TEST_URL"):
                raise RuntimeError("DATABASE_URL changed before migration")
            command.upgrade(cfg, "080_expense_gl_review")
            from app.api.routes.expense_gl_review import CategoryReviewInput, DraftReviewInput
            from app.services import expense_gl_review
            cls.CategoryReviewInput, cls.DraftReviewInput = CategoryReviewInput, DraftReviewInput
            cls.expense_review = expense_gl_review
        except BaseException:
            posting_support.BorrowingGLPostingPostgresTests.tearDownClass.__func__(cls)
            raise

    @classmethod
    def tearDownClass(cls):
        posting_support.BorrowingGLPostingPostgresTests.tearDownClass.__func__(cls)

    def setUp(self):
        posting_support.BorrowingGLPostingPostgresTests.setUp(self)
        self.expense_ledger = uuid4()
        flags = patch.dict(os.environ, {"TENALI_EXPENSE_GL_REVIEW_ENABLED": "true",
                                        "TENALI_EXPENSE_GL_TEST_COMPANY_IDS": str(self.company)})
        flags.start()
        self.addCleanup(flags.stop)
        with self.engine.begin() as conn:
            conn.execute(text("""insert into gl_accounts(id,company_id,code,name,account_type)
                values(:id,:company,'RENT','Rent','expense')"""),
                {"id": self.expense_ledger, "company": self.company})
            conn.execute(text("insert into expense_gl_test_allowlist(company_id,reason) values(:company,'Disposable')"),
                         {"company": self.company})

    def approved(self):
        with self.session() as db:
            review = self.expense_review.review_category(db, self.CategoryReviewInput(
                category="Rent", ledger_account_id=self.expense_ledger, notes="Reviewed category"))
            result = self.expense_review.approve_category(db, review["id"])
        self.assertEqual(result["state"], "review_only")
        return result

    def payload(self, **changes):
        values = dict(category="Rent", account_id=self.bank, amount=Decimal("10.50"),
                      expense_date=date(2026, 1, 2), description="Rent",
                      zero_tax_confirmation="ZERO TAX", idempotency_key=str(uuid4()))
        values.update(changes)
        return self.DraftReviewInput(**values)

    def draft(self, payload):
        with self.session() as db:
            return self.expense_review.review_draft(db, payload)

    def test_explicit_approval_zero_tax_and_concurrent_idempotency_do_not_post(self):
        self.approved()
        payload = self.payload()
        gate = Barrier(2, timeout=15)
        def run(_):
            gate.wait()
            return self.draft(payload)
        with ThreadPoolExecutor(max_workers=2) as pool:
            rows = list(pool.map(run, range(2)))
        self.assertEqual(rows[0]["id"], rows[1]["id"])
        self.assertEqual(rows[0]["amount"], "10.50")
        self.assertEqual(rows[0]["state"], "review_only")
        self.assertFalse(rows[0]["posting_available"])
        with self.assertRaises(HTTPException) as error:
            self.draft(self.payload(idempotency_key=payload.idempotency_key, amount=Decimal("11")))
        self.assertEqual(error.exception.status_code, 409)
        with self.session() as db:
            self.assertFalse(self.expense_review.status(db)["posting_available"])
            for table in ("expenses", "account_transactions", "gl_vouchers"):
                self.assertEqual(db.execute(text(f"select count(*) from {table}")).scalar_one(), 0)
            self.assertEqual(db.execute(text("select count(*) from expense_gl_draft_reviews")).scalar_one(), 1)

    def test_draft_list_works_before_posting_migration(self):
        self.approved()
        first = self.draft(self.payload())
        second = self.draft(self.payload(amount=Decimal("3")))
        with self.session() as db:
            page = self.expense_review.list_drafts(db, 1)
            self.assertEqual(page["items"][0]["id"], second["id"])
            self.assertIsNone(page["items"][0]["transaction_id"])
            self.assertFalse(page["items"][0]["reversed"])
            last = self.expense_review.list_drafts(db, 1, page["next_cursor"])
            self.assertEqual(last["items"][0]["id"], first["id"])
            self.assertIsNone(last["next_cursor"])
            with self.assertRaises(HTTPException) as error:
                self.expense_review.list_drafts(db, 1, uuid4())
            self.assertEqual(error.exception.status_code, 404)
        with self.session(actor=self.staff, role="staff") as db, self.assertRaises(HTTPException) as error:
            self.expense_review.list_drafts(db, 1)
        self.assertEqual(error.exception.status_code, 403)

    def test_zero_tax_and_exact_category_are_explicit(self):
        self.approved()
        for value in (None, "zero tax", "GST", ""):
            with self.subTest(value=value), self.assertRaises(ValidationError):
                self.payload(zero_tax_confirmation=value)
        with self.assertRaises(HTTPException):
            self.draft(self.payload(category="rent"))
        with self.assertRaises(HTTPException):
            self.draft(self.payload(account_id=uuid4()))
        with self.session() as db:
            with self.assertRaises(DBAPIError), db.begin_nested():
                db.execute(text("""insert into expense_gl_draft_reviews
                    (company_id,category,account_id,amount,expense_date,description,zero_tax_confirmation,
                     request_key,request_hash,reviewed_by)
                    values(:company,'Rent',:account,10,:day,'Rent','INFERRED','invalid-key',:hash,:actor)"""),
                    {"company": self.company, "account": self.bank, "day": date(2026, 1, 2),
                     "hash": "a" * 64, "actor": self.owner})

    def test_review_approval_and_draft_are_immutable(self):
        approval = self.approved()
        draft = self.draft(self.payload())
        with self.engine.begin() as conn:
            for statement, id in (
                ("update expense_gl_category_reviews set notes='changed' where id=:id", approval["review_id"]),
                ("delete from expense_gl_category_approvals where review_id=:id", approval["review_id"]),
                ("update expense_gl_draft_reviews set amount=20 where id=:id", draft["id"]),
            ):
                with self.subTest(statement=statement), self.assertRaises(DBAPIError), conn.begin_nested():
                    conn.execute(text(statement), {"id": id})

    def test_tenant_role_and_allowlist_cannot_be_spoofed(self):
        with self.session(actor=self.staff) as db:
            with self.assertRaises(HTTPException) as error:
                self.expense_review.review_category(db, self.CategoryReviewInput(
                    category="Rent", ledger_account_id=self.expense_ledger, notes="not owner"))
            self.assertEqual(error.exception.status_code, 403)
            with self.assertRaises(DBAPIError), db.begin_nested():
                db.execute(text("""insert into expense_gl_category_reviews
                    (company_id,category,ledger_account_id,reviewed_by,notes)
                    values(:company,'Rent',:ledger,:owner,'spoof')"""),
                    {"company": self.company, "ledger": self.expense_ledger, "owner": self.owner})
        with self.session(self.other) as db:
            self.assertEqual(db.execute(text("select count(*) from expense_gl_category_reviews")).scalar_one(), 0)
        with self.engine.begin() as conn:
            conn.execute(text("delete from expense_gl_test_allowlist where company_id=:company"),
                         {"company": self.company})
        with self.session() as db, self.assertRaises(HTTPException) as error:
            self.expense_review.status(db)
        self.assertEqual(error.exception.status_code, 403)

    def test_review_rollback_leaves_no_approval(self):
        with self.session() as db:
            self.expense_review.review_category(db, self.CategoryReviewInput(
                category="Rent", ledger_account_id=self.expense_ledger, notes="Rollback"))
            db.rollback()
        with self.session() as db:
            self.assertEqual(self.expense_review.status(db)["category_reviews"], [])

    def test_invalid_or_cross_tenant_ledgers_cannot_be_approved(self):
        with self.session() as db:
            for ledger in (self.cash_ledger, self.liability, uuid4()):
                with self.subTest(ledger=ledger), self.assertRaises(HTTPException):
                    self.expense_review.review_category(db, self.CategoryReviewInput(
                        category="Rent", ledger_account_id=ledger, notes="Invalid"))
