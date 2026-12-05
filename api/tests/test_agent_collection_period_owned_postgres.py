"""Legacy collection/period-close synchronization on the owned PostgreSQL cluster."""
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
class LegacyCollectionPeriodOwnedPostgresTests(unittest.TestCase):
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
        flags = {"TENALI_GENERAL_LEDGER_ENABLED": "", "TENALI_CASH_GL_ENABLED": "",
                 "TENALI_SALES_GL_ENABLED": "", "TENALI_SALES_COLLECTION_GL_ENABLED": ""}
        flag_patch = patch.dict(os.environ, flags)
        flag_patch.start()
        self.addCleanup(flag_patch.stop)
        from app.services import sales_collection_gl
        self.assertFalse(sales_collection_gl.available())
        self.bank, self.receivable = uuid4(), uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into accounts(id,company_id,nickname,account_type)
                values(:id,:company,'Legacy bank','bank')"""),
                {"id": self.bank, "company": self.company})
            conn.execute(text("""insert into receivables(id,company_id,party_id,amount_due)
                values(:id,:company,:party,100)"""),
                {"id": self.receivable, "company": self.company, "party": self.party})

    def collect(self, db, key="collection-period-race"):
        from app.schemas.collections import ReceivablePaymentCreate
        from app.services.collections_service import CollectionsService
        return CollectionsService(db).collect_receivable(str(self.receivable), str(self.company),
            ReceivablePaymentCreate(amount=Decimal("10"), account_id=self.bank, payment_mode="bank",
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
        self.fail("Expected transaction did not block on the period lock")

    def test_close_waits_for_collection_commit(self):
        ready = Queue()
        def close():
            with self.session() as db:
                ready.put(db.execute(text("select pg_backend_pid()")).scalar_one())
                self.close(db)
        with self.session() as collection:
            original = self.collect(collection)
            blocker = collection.execute(text("select pg_backend_pid()")).scalar_one()
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(close)
                try:
                    self.wait_for_blocker(ready.get(timeout=8), blocker)
                    with self.assertRaises(FutureTimeout):
                        future.result(timeout=0.2)
                finally:
                    collection.commit()
                future.result(timeout=10)
        with self.session() as db:
            self.assertEqual(self.collect(db)["id"], original["id"])
            with self.assertRaises(HTTPException) as error:
                self.collect(db, "collection-after-closure")
            self.assertEqual(error.exception.status_code, 422)
            self.assertEqual(db.execute(text("select amount_received from receivables where id=:id"),
                                        {"id": self.receivable}).scalar_one(), Decimal("10"))

    def test_collection_waits_before_locking_receivable_and_rejects_closed_period(self):
        from app.services import general_ledger
        ready = Queue()
        def collect():
            with self.session() as db:
                ready.put(db.execute(text("select pg_backend_pid()")).scalar_one())
                self.collect(db)
        with self.session() as closer:
            general_ledger.lock_ledger_period(closer, str(self.company))
            blocker = closer.execute(text("select pg_backend_pid()")).scalar_one()
            closer.execute(text("""insert into accounting_period_locks(company_id,period_start,period_end,is_active)
                values(:company,:day,:day,true)"""), {"company": self.company, "day": self.day})
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(collect)
                try:
                    self.wait_for_blocker(ready.get(timeout=8), blocker)
                    with self.session() as observer:
                        observer.execute(text("set local lock_timeout='1s'"))
                        observer.execute(text("select id from receivables where id=:id for update"),
                                         {"id": self.receivable})
                finally:
                    closer.commit()
                with self.assertRaises(HTTPException) as error:
                    future.result(timeout=10)
                self.assertEqual(error.exception.status_code, 422)
        with self.session() as db:
            self.assertEqual(db.execute(text("""select count(*) from receivable_payments
                where company_id=:company and receivable_id=:receivable"""),
                {"company": self.company, "receivable": self.receivable}).scalar_one(), 0)

    def test_repeatable_read_collection_rejects_stale_period_snapshot(self):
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
                self.collect(db)
            self.assertEqual(error.exception.status_code, 422)
            self.assertIn("READ COMMITTED", error.exception.detail)
            db.rollback()

    def update_status(self, db):
        from app.schemas.collections import ReceivableStatusUpdate
        from app.services.collections_service import CollectionsService
        return CollectionsService(db).update_receivable_status(
            str(self.receivable), str(self.company),
            ReceivableStatusUpdate(status="BAD_DEBT", bad_debt_reason="Uncollectible"), commit=False)

    def test_receivable_status_and_close_serialize_before_receivable_lock(self):
        from app.services import general_ledger
        ready = Queue()
        def update():
            with self.session() as db:
                ready.put(db.execute(text("select pg_backend_pid()")).scalar_one())
                self.update_status(db)
        with self.session() as closer:
            general_ledger.lock_ledger_period(closer, str(self.company))
            blocker = closer.execute(text("select pg_backend_pid()")).scalar_one()
            closer.execute(text("""insert into accounting_period_locks(company_id,period_start,period_end,is_active)
                values(:company,:day,:day,true)"""), {"company": self.company, "day": date.today()})
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(update)
                try:
                    self.wait_for_blocker(ready.get(timeout=8), blocker)
                    with self.session() as observer:
                        observer.execute(text("set local lock_timeout='1s'"))
                        observer.execute(text("select id from receivables where id=:id for update"),
                                         {"id": self.receivable})
                finally:
                    closer.commit()
                with self.assertRaises(HTTPException) as error:
                    future.result(timeout=10)
                self.assertEqual(error.exception.status_code, 422)
        with self.session() as db:
            self.assertNotEqual(db.execute(text("select status from receivables where id=:id"),
                                           {"id": self.receivable}).scalar_one(), "BAD_DEBT")

    def test_close_waits_for_receivable_status_change(self):
        from app.schemas.accounts import PeriodLockCreate
        from app.services.accounts_service import AccountsService
        ready = Queue()
        def close():
            with self.session() as db:
                ready.put(db.execute(text("select pg_backend_pid()")).scalar_one())
                AccountsService(db).close_period(str(self.company),
                    PeriodLockCreate(period_start=date.today(), period_end=date.today()))
        with self.session() as writer:
            self.update_status(writer)
            blocker = writer.execute(text("select pg_backend_pid()")).scalar_one()
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(close)
                try:
                    self.wait_for_blocker(ready.get(timeout=8), blocker)
                    with self.assertRaises(FutureTimeout):
                        future.result(timeout=0.2)
                finally:
                    writer.commit()
                future.result(timeout=10)

    def test_receivable_status_rejects_stale_repeatable_read_snapshot(self):
        from app.schemas.accounts import PeriodLockCreate
        from app.services.accounts_service import AccountsService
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
                AccountsService(closer).close_period(str(self.company),
                    PeriodLockCreate(period_start=date.today(), period_end=date.today()))
            with self.assertRaises(HTTPException) as error:
                self.update_status(db)
            self.assertEqual(error.exception.status_code, 422)
            self.assertIn("READ COMMITTED", error.exception.detail)
            db.rollback()
