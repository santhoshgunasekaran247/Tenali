"""Verify cash ledger activation after a protected test opening voucher."""
from datetime import date
from decimal import Decimal
import os
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

import test_093_test_opening_balances_owned_postgres as opening
import test_borrowing_gl_review_postgres as fixture


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the owned PostgreSQL runner")
class OpeningCashTests(unittest.TestCase):
    revision_target = "097_test_cash_after_opening"
    setUpClass = classmethod(opening.TestOpeningBalances.setUpClass.__func__)
    tearDownClass = classmethod(opening.TestOpeningBalances.tearDownClass.__func__)
    setUp = fixture.BorrowingGLReviewPostgresTests.setUp
    connection = opening.TestOpeningBalances.connection
    insert_session = opening.TestOpeningBalances.insert_session
    bind = opening.TestOpeningBalances.bind
    proof = opening.TestOpeningBalances.proof
    set_proof = opening.TestOpeningBalances.set_proof
    allow = opening.TestOpeningBalances.allow
    lines = opening.TestOpeningBalances.lines
    post = opening.TestOpeningBalances.post
    authorize = opening.TestOpeningBalances.authorize

    def test_cash_can_follow_a_protected_non_cash_opening(self):
        from app.schemas.accounts import AccountTransactionCreate
        from app.services import cash_gl, general_ledger_interface
        from app.services.accounts_service import AccountsService

        cookie, _ = self.insert_session()
        self.allow()
        bank, bank_ledger = uuid4(), uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into gl_accounts(id,company_id,code,name,account_type)
                values(:id,:company,'BANK','Bank','asset')"""), {"id": bank_ledger, "company": self.company})
            conn.execute(text("""insert into accounts(id,company_id,nickname,account_type)
                values(:id,:company,'Bank','bank')"""), {"id": bank, "company": self.company})
        with self.connection() as conn:
            self.authorize(conn, cookie)
            self.post(conn)
        flags = {"TENALI_GENERAL_LEDGER_ENABLED": "true", "TENALI_CASH_GL_ENABLED": "true",
                 "TENALI_CASH_GL_TEST_COMPANY_IDS": str(self.company)}
        with patch.dict(os.environ, flags):
            with fixture.BorrowingGLReviewPostgresTests.session(self) as db:
                cash_gl.set_mapping(db, self.company, bank, bank_ledger)
                self.assertEqual(cash_gl.activate(db, self.company, "NEW TEST TENANT"), {"active": True})
            with fixture.BorrowingGLReviewPostgresTests.session(self) as db:
                tx = AccountsService(db).create_transaction(str(self.company), AccountTransactionCreate(
                    amount=Decimal("10.00"), transaction_date=date(2026, 1, 2),
                    to_account_id=bank, counterpart_ledger_account_id=self.liability), commit=False)
            with fixture.BorrowingGLReviewPostgresTests.session(self) as db:
                report = general_ledger_interface.trial_balance(db, str(self.company), date(2026, 1, 2), all_posted=True)
                self.assertEqual(report["debit_total"], Decimal("35.00"))
                self.assertEqual(report["credit_total"], Decimal("35.00"))
                self.assertIsNotNone(db.execute(text("""select cash_gl_voucher_id from account_transactions
                    where company_id=:company and id=:id"""),
                    {"company": self.company, "id": tx["id"]}).scalar_one())

    def test_cash_opening_on_preexisting_mapping_cannot_activate(self):
        from app.services import cash_gl

        cookie, _ = self.insert_session()
        self.allow()
        bank = uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into accounts(id,company_id,nickname,account_type)
                values(:id,:company,'Bank','bank')"""), {"id": bank, "company": self.company})
        flags = {"TENALI_GENERAL_LEDGER_ENABLED": "true", "TENALI_CASH_GL_ENABLED": "true",
                 "TENALI_CASH_GL_TEST_COMPANY_IDS": str(self.company)}
        with patch.dict(os.environ, flags):
            with fixture.BorrowingGLReviewPostgresTests.session(self) as db:
                cash_gl.set_mapping(db, self.company, bank, self.asset)
            with self.connection() as conn:
                self.authorize(conn, cookie)
                self.post(conn)
            with self.connection() as conn:
                self.bind(conn)
                with self.assertRaises(DBAPIError) as error, conn.begin_nested():
                    conn.execute(text("update companies set cash_gl_active=true where id=:company"),
                                 {"company": self.company})
                self.assertEqual(error.exception.orig.sqlstate, "23514")
            with fixture.BorrowingGLReviewPostgresTests.session(self) as db:
                with self.assertRaises(HTTPException) as error:
                    cash_gl.activate(db, self.company, "NEW TEST TENANT")
                self.assertEqual(error.exception.status_code, 422)
                self.assertFalse(db.execute(text("select cash_gl_active from companies where id=:company"),
                                            {"company": self.company}).scalar_one())

    def test_another_voucher_still_blocks_activation(self):
        from app.schemas.general_ledger import LedgerLine, VoucherCreate
        from app.services import cash_gl, general_ledger

        cookie, _ = self.insert_session()
        self.allow()
        with self.connection() as conn:
            self.authorize(conn, cookie)
            self.post(conn)
        flags = {"TENALI_GENERAL_LEDGER_ENABLED": "true", "TENALI_CASH_GL_ENABLED": "true",
                 "TENALI_CASH_GL_TEST_COMPANY_IDS": str(self.company)}
        with patch.dict(os.environ, flags):
            with fixture.BorrowingGLReviewPostgresTests.session(self) as db:
                general_ledger.post_voucher(db, self.company, VoucherCreate(
                    voucher_date=date(2026, 1, 2), description="Other entry",
                    source_type="manual", source_id=str(uuid4()),
                    lines=[LedgerLine(account_id=self.asset, debit=Decimal("1"), credit=Decimal("0")),
                           LedgerLine(account_id=self.liability, debit=Decimal("0"), credit=Decimal("1"))]))
            with self.connection() as conn:
                self.bind(conn)
                with self.assertRaises(DBAPIError) as error, conn.begin_nested():
                    conn.execute(text("update companies set cash_gl_active=true where id=:company"),
                                 {"company": self.company})
                self.assertEqual(error.exception.orig.sqlstate, "23514")
            with fixture.BorrowingGLReviewPostgresTests.session(self) as db:
                with self.assertRaises(HTTPException) as error:
                    cash_gl.activate(db, self.company, "NEW TEST TENANT")
                self.assertEqual(error.exception.status_code, 422)

    def test_opening_evidence_is_tenant_scoped_and_allowlisted(self):
        cookie, _ = self.insert_session()
        self.allow()
        with self.connection() as conn:
            self.authorize(conn, cookie)
            voucher = self.post(conn)[0]
            self.assertEqual(conn.execute(text("select public.test_cash_opening_voucher(:company)"),
                                          {"company": self.company}).scalar_one(), voucher)
            self.assertIsNone(conn.execute(text("select public.test_cash_opening_voucher(:company)"),
                                           {"company": self.other}).scalar_one())
        with self.engine.begin() as conn:
            conn.execute(text("delete from service_gl_policy_test_allowlist where company_id=:company"),
                         {"company": self.company})
        with self.connection() as conn:
            self.bind(conn)
            self.assertIsNone(conn.execute(text("select public.test_cash_opening_voucher(:company)"),
                                           {"company": self.company}).scalar_one())
