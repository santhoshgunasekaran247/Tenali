"""Revision 111: accountant-scoped store close vouchers (owned PostgreSQL only)."""

import os
import unittest
from datetime import date
from decimal import Decimal
from unittest.mock import patch
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

import test_borrowing_gl_review_postgres as support
from app.schemas.general_ledger import LedgerLine
from app.schemas.general_ledger_http import StoreDailyCloseInput, StoreDailyCloseReversalInput
from app.services import store_daily_closing


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the isolated PostgreSQL runner")
class AccountantStoreDailyCloseTests(unittest.TestCase):
    revision_target = "111_accountant_store_day_close"
    setUpClass = classmethod(support.BorrowingGLReviewPostgresTests.setUpClass.__func__)
    tearDownClass = classmethod(support.BorrowingGLReviewPostgresTests.tearDownClass.__func__)
    setUp = support.BorrowingGLReviewPostgresTests.setUp
    session = support.BorrowingGLReviewPostgresTests.session

    def setUp(self):
        support.BorrowingGLReviewPostgresTests.setUp(self)
        with self.engine.connect() as conn:
            self.store = conn.execute(
                text("select id from stores where company_id=:company"), {"company": self.company}
            ).scalar_one()
        self.income = uuid4()
        self.customer = uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into gl_accounts(id,company_id,code,name,account_type)
                values(:id,:company,'S','Sales','income')"""),
                {"id": self.income, "company": self.company})
            conn.execute(text("""insert into parties(id,company_id,party_type,legal_name)
                values(:id,:company,'customer','Store close customer')"""),
                {"id": self.customer, "company": self.company})
            conn.execute(text("update tenant_memberships set role='accountant' where company_id=:company and user_id=:owner"),
                         {"company": self.company, "owner": self.owner})

    def payload(self, *, amount="10.00", notes=""):
        return StoreDailyCloseInput(
            store_id=self.store,
            business_date=date.today(),
            notes=notes,
            confirmation="CLOSE STORE DAY",
            lines=[
                LedgerLine(account_id=self.asset, debit=Decimal(amount)),
                LedgerLine(account_id=self.income, credit=Decimal(amount)),
            ],
        )

    def enabled(self):
        return patch.dict(os.environ, {
            "TENALI_STORE_DAILY_CLOSE_ENABLED": "true",
            "TENALI_STORE_DAILY_CLOSE_COMPANY_IDS": str(self.company),
        })

    def test_accountant_can_create_idempotent_close_and_reverse_it(self):
        with self.enabled(), self.session(role="accountant") as db:
            posted = store_daily_closing.create(db, self.company, self.payload(notes="cash close"))
            replay = store_daily_closing.create(db, self.company, self.payload(notes="cash close"))
            self.assertFalse(posted["replayed"])
            self.assertTrue(replay["replayed"])
            self.assertEqual(posted["id"], replay["id"])
            voucher = db.execute(text("""select posted,source_type,voucher_date from gl_vouchers
                where company_id=:company and id=:voucher"""),
                {"company": self.company, "voucher": posted["voucher_id"]}).one()
            self.assertEqual(tuple(voucher), (True, "store_daily_close", date.today()))
            with self.assertRaises(HTTPException) as failure:
                store_daily_closing.create(db, self.company, self.payload(amount="11.00", notes="changed"))
            self.assertEqual(failure.exception.status_code, 409)

            with self.assertRaises(DBAPIError), db.begin_nested():
                db.execute(text("""insert into invoices(company_id,store_id,invoice_number,customer_party_id)
                    values(:company,:store,'CLOSED-DAY',:customer)"""),
                    {"company": self.company, "store": self.store, "customer": self.customer})

            reversed_close = store_daily_closing.reverse(
                db, self.company, posted["id"],
                StoreDailyCloseReversalInput(voucher_date=date.today(), reason="Correct daily totals"),
            )
            replay_reversal = store_daily_closing.reverse(
                db, self.company, posted["id"],
                StoreDailyCloseReversalInput(voucher_date=date.today(), reason="Correct daily totals"),
            )
            self.assertEqual(reversed_close["reversal_voucher_id"], replay_reversal["reversal_voucher_id"])
            self.assertTrue(replay_reversal["replayed"])
            db.execute(text("""insert into invoices(company_id,store_id,invoice_number,customer_party_id)
                values(:company,:store,'REOPENED-DAY',:customer)"""),
                {"company": self.company, "store": self.store, "customer": self.customer})

    def test_non_accountant_and_unallowlisted_tenant_are_rejected(self):
        with self.enabled(), self.session(role="staff") as db:
            with self.assertRaises(HTTPException) as failure:
                store_daily_closing.create(db, self.company, self.payload())
            self.assertEqual(failure.exception.status_code, 403)
        with patch.dict(os.environ, {
            "TENALI_STORE_DAILY_CLOSE_ENABLED": "true",
            "TENALI_STORE_DAILY_CLOSE_COMPANY_IDS": str(self.other),
        }), self.session(role="accountant") as db:
            with self.assertRaises(HTTPException) as failure:
                store_daily_closing.create(db, self.company, self.payload())
            self.assertEqual(failure.exception.status_code, 403)
