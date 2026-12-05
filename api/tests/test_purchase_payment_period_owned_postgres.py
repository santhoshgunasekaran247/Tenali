"""Legacy vendor-payment and period-close synchronization on the owned cluster."""
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from datetime import date
from decimal import Decimal
import os
from queue import Queue
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.orm import Session

import test_borrowing_gl_review_postgres as support


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the isolated PostgreSQL runner")
class PurchasePaymentPeriodOwnedPostgresTests(unittest.TestCase):
    revision_target = "084_purchase_gl_payments"
    session = support.BorrowingGLReviewPostgresTests.session
    day = date(2026, 1, 2)

    @classmethod
    def setUpClass(cls):
        support.BorrowingGLReviewPostgresTests.setUpClass.__func__(cls)

    @classmethod
    def tearDownClass(cls):
        support.BorrowingGLReviewPostgresTests.tearDownClass.__func__(cls)

    def setUp(self):
        support.BorrowingGLReviewPostgresTests.setUp(self)
        flags = patch.dict(os.environ, {"TENALI_GENERAL_LEDGER_ENABLED": "", "TENALI_CASH_GL_ENABLED": "",
                                        "TENALI_PURCHASE_GL_ENABLED": "", "TENALI_PURCHASE_PAYMENT_GL_ENABLED": ""})
        flags.start()
        self.addCleanup(flags.stop)
        self.bank, self.purchase = uuid4(), uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into accounts(id,company_id,nickname,account_type)
                values(:id,:company,'Bank','bank')"""), {"id": self.bank, "company": self.company})
            conn.execute(text("""insert into purchases(id,company_id,vendor_party_id,purchase_date,subtotal,total)
                values(:id,:company,:party,'2026-01-01',100,100)"""),
                {"id": self.purchase, "company": self.company, "party": self.party})

    def pay(self, db, key="vendor-period-retry"):
        from app.schemas.purchases import PurchasePaymentCreate
        from app.services.purchases_service import PurchasesService
        return PurchasesService(db).add_purchase_payment(str(self.purchase), str(self.company),
            PurchasePaymentCreate(amount=Decimal("10"), account_id=self.bank, payment_mode="bank",
                                  payment_date=self.day, idempotency_key=key), commit=False)

    def close(self, db):
        from app.schemas.accounts import PeriodLockCreate
        from app.services.accounts_service import AccountsService
        return AccountsService(db).close_period(str(self.company),
            PeriodLockCreate(period_start=self.day, period_end=self.day))

    def wait_for_blocker(self, pid, blocker):
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            with self.engine.connect() as observer:
                if blocker in observer.execute(text("select pg_blocking_pids(:pid)"), {"pid": pid}).scalar_one():
                    return
            time.sleep(0.02)
        self.fail("Expected payment or close to block on the period lock")

    def test_close_waits_for_vendor_payment(self):
        ready = Queue()
        def close():
            with self.session() as db:
                ready.put(db.execute(text("select pg_backend_pid()")).scalar_one())
                self.close(db)
        with self.session() as payment:
            original = self.pay(payment)
            blocker = payment.execute(text("select pg_backend_pid()")).scalar_one()
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(close)
                try:
                    self.wait_for_blocker(ready.get(timeout=8), blocker)
                    with self.assertRaises(FutureTimeout):
                        future.result(timeout=0.2)
                finally:
                    payment.commit()
                future.result(timeout=10)
        with self.session() as db:
            self.assertEqual(str(self.pay(db)["id"]), str(original["id"]))
            with self.assertRaises(HTTPException) as error:
                self.pay(db, "vendor-period-new")
            self.assertEqual(error.exception.status_code, 422)

    def test_vendor_payment_waits_before_purchase_lock_and_rejects_closed_period(self):
        from app.services import general_ledger
        ready = Queue()
        def pay():
            with self.session() as db:
                ready.put(db.execute(text("select pg_backend_pid()")).scalar_one())
                self.pay(db)
        with self.session() as closer:
            general_ledger.lock_ledger_period(closer, str(self.company))
            blocker = closer.execute(text("select pg_backend_pid()")).scalar_one()
            closer.execute(text("""insert into accounting_period_locks(company_id,period_start,period_end,is_active)
                values(:company,:day,:day,true)"""), {"company": self.company, "day": self.day})
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(pay)
                try:
                    self.wait_for_blocker(ready.get(timeout=8), blocker)
                    with self.session() as observer:
                        observer.execute(text("set local lock_timeout='1s'"))
                        observer.execute(text("select id from purchases where id=:id for update"), {"id": self.purchase})
                finally:
                    closer.commit()
                with self.assertRaises(HTTPException) as error:
                    future.result(timeout=10)
                self.assertEqual(error.exception.status_code, 422)
        with self.session() as db:
            self.assertEqual(db.execute(text("select count(*) from purchase_payments where purchase_id=:id"),
                                        {"id": self.purchase}).scalar_one(), 0)

    def test_repeatable_read_vendor_payment_rejects_stale_period_snapshot(self):
        with Session(self.engine) as db:
            db.connection(execution_options={"isolation_level": "REPEATABLE READ"})
            db.info.update(tenant_context={"company_id": str(self.company), "user_id": str(self.owner), "role": "owner"},
                           tenali_managed_schema=True)
            db.execute(text("set local role tenali_runtime"))
            db.execute(text("""select set_config('app.tenant_id',:company,true),
                set_config('app.actor_user_id',:actor,true)"""),
                {"company": str(self.company), "actor": str(self.owner)})
            db.execute(text("select count(*) from accounting_period_locks")).scalar_one()
            with self.session() as closer:
                self.close(closer)
            with self.assertRaises(HTTPException) as error:
                self.pay(db)
            self.assertEqual(error.exception.status_code, 422)
            self.assertIn("READ COMMITTED", error.exception.detail)
            db.rollback()
