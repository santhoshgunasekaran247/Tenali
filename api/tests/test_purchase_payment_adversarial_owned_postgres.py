"""Adversarial linked vendor-payment checks on the runner-owned cluster."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date
import os
from queue import Queue
from threading import Barrier
import time
import unittest
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import text

import test_purchase_payment_gl_postgres as support


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the isolated PostgreSQL runner")
class PurchasePaymentAdversarialOwnedPostgresTests(unittest.TestCase):
    session = support.PurchasePaymentGLPostgresTests.session
    pay = support.PurchasePaymentGLPostgresTests.pay

    @classmethod
    def setUpClass(cls):
        support.PurchasePaymentGLPostgresTests.setUpClass.__func__(cls)
        try:
            from alembic import command
            from alembic.config import Config
            root = support.support.borrowing_tests.support.ROOT
            cfg = Config(str(root / "api" / "alembic.ini"))
            cfg.set_main_option("script_location", str(root / "api" / "alembic"))
            if os.environ.get("DATABASE_URL") != os.environ.get("BORROWING_GL_TEST_URL"):
                raise RuntimeError("DATABASE_URL changed before migration")
            command.upgrade(cfg, "085_inventory_runtime_fence")
        except BaseException:
            support.PurchasePaymentGLPostgresTests.tearDownClass.__func__(cls)
            raise

    @classmethod
    def tearDownClass(cls):
        support.PurchasePaymentGLPostgresTests.tearDownClass.__func__(cls)

    def setUp(self):
        support.PurchasePaymentGLPostgresTests.setUp(self)

    def transaction(self):
        with self.session() as db:
            return db.execute(text("""select id from account_transactions
                where company_id=:company and source_type='purchase_payment'"""),
                {"company": self.company}).scalar_one()

    def wait_blocked(self, pid, blocker):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            with self.engine.connect() as observer:
                if blocker in observer.execute(text("select pg_blocking_pids(:pid)"),
                                               {"pid": pid}).scalar_one():
                    return
            time.sleep(0.02)
        self.fail("Expected operation to wait for the other transaction")

    def test_reversal_waits_for_close_before_purchase_lock_and_is_atomic(self):
        from app.schemas.accounts import TransactionReverseCreate
        from app.services.general_ledger import lock_ledger_period

        self.pay("20", "close-before-reversal")
        transaction = self.transaction()
        ready = Queue()

        def reverse():
            with self.session() as db:
                ready.put(db.execute(text("select pg_backend_pid()")).scalar_one())
                return self.AccountsService(db).reverse_transaction(str(transaction), str(self.company),
                    TransactionReverseCreate(transaction_date=date(2026, 1, 3)), commit=False)

        with self.session() as closer:
            lock_ledger_period(closer, str(self.company))
            blocker = closer.execute(text("select pg_backend_pid()")).scalar_one()
            closer.execute(text("""insert into accounting_period_locks(company_id,period_start,period_end)
                values(:company,'2026-01-03','2026-01-03')"""), {"company": self.company})
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(reverse)
                try:
                    self.wait_blocked(ready.get(timeout=8), blocker)
                    with self.session() as observer:
                        observer.execute(text("set local lock_timeout='1s'"))
                        observer.execute(text("select id from purchases where id=:id for update"),
                                         {"id": self.purchase_id})
                finally:
                    closer.commit()
                with self.assertRaises(HTTPException) as error:
                    future.result(timeout=10)
                self.assertEqual(error.exception.status_code, 422)
        with self.session() as db:
            self.assertEqual(db.execute(text("""select count(*) from account_transactions
                where company_id=:company and reversal_of_transaction_id=:id"""),
                {"company": self.company, "id": transaction}).scalar_one(), 0)
            self.assertEqual(db.execute(text("select amount_paid from purchases where id=:id"),
                                        {"id": self.purchase_id}).scalar_one(), 20)
            self.assertIsNone(db.execute(text("""select reversed_at from purchase_payments
                where company_id=:company and purchase_id=:id"""),
                {"company": self.company, "id": self.purchase_id}).scalar_one())

    def test_concurrent_reversal_retries_create_one_reversal(self):
        from app.schemas.accounts import TransactionReverseCreate

        self.pay("20", "concurrent-reversal")
        transaction = self.transaction()
        barrier = Barrier(2, timeout=15)

        def reverse():
            barrier.wait()
            with self.session() as db:
                result = self.AccountsService(db).reverse_transaction(str(transaction), str(self.company),
                    TransactionReverseCreate(transaction_date=date(2026, 1, 3)), commit=False)
                return result["reversal_transaction"]["id"]

        with ThreadPoolExecutor(max_workers=2) as pool:
            ids = list(pool.map(lambda _: reverse(), range(2)))
        self.assertEqual(ids[0], ids[1])
        with self.session() as db:
            row = db.execute(text("""select p.amount_paid,pp.reversed_by_transaction_id,
                (select count(*) from account_transactions t where t.company_id=p.company_id
                 and t.reversal_of_transaction_id=:transaction) as reversals
                from purchases p join purchase_payments pp on pp.company_id=p.company_id and pp.purchase_id=p.id
                where p.company_id=:company and p.id=:purchase"""),
                {"transaction": transaction, "company": self.company, "purchase": self.purchase_id}).one()
            self.assertEqual(row.amount_paid, 0)
            self.assertEqual(row.reversed_by_transaction_id, ids[0])
            self.assertEqual(row.reversals, 1)

    def test_close_waits_for_reversal_and_rejects_cancellation_in_closed_period(self):
        from app.schemas.accounts import PeriodLockCreate, TransactionReverseCreate
        from app.services.document_cancellation import Cancellation, cancel_document

        self.pay("20", "reversal-before-close")
        transaction = self.transaction()
        ready = Queue()

        def close():
            with self.session() as db:
                ready.put(db.execute(text("select pg_backend_pid()")).scalar_one())
                return self.AccountsService(db).close_period(str(self.company), PeriodLockCreate(
                    period_start=date(2026, 1, 3), period_end=date(2026, 1, 3)))

        with self.session() as reversal:
            result = self.AccountsService(reversal).reverse_transaction(str(transaction), str(self.company),
                TransactionReverseCreate(transaction_date=date(2026, 1, 3)), commit=False)
            blocker = reversal.execute(text("select pg_backend_pid()")).scalar_one()
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(close)
                try:
                    self.wait_blocked(ready.get(timeout=8), blocker)
                finally:
                    reversal.commit()
                self.assertTrue(future.result(timeout=10)["is_active"])
        with self.session() as db:
            retry = self.AccountsService(db).reverse_transaction(str(transaction), str(self.company),
                TransactionReverseCreate(transaction_date=date(2026, 1, 3)), commit=False)
            self.assertEqual(retry["reversal_transaction"]["id"], result["reversal_transaction"]["id"])
        with self.assertRaises(HTTPException) as error:
            with self.session() as db:
                cancel_document(db, str(self.company), "purchase", str(self.purchase_id),
                    Cancellation(reason="Void", cancellation_date=date(2026, 1, 3)), commit=False)
        self.assertEqual(error.exception.status_code, 422)
        with self.session() as db:
            self.assertEqual(db.execute(text("select status from purchases where id=:id"),
                                        {"id": self.purchase_id}).scalar_one(), "POSTED")

    def test_cancellation_waits_for_reversal_and_rechecks_chronology(self):
        from app.schemas.accounts import TransactionReverseCreate
        from app.services.document_cancellation import Cancellation, cancel_document

        self.pay("20", "cancel-race")
        transaction = self.transaction()
        ready = Queue()

        def cancel():
            with self.session() as db:
                ready.put(db.execute(text("select pg_backend_pid()")).scalar_one())
                return cancel_document(db, str(self.company), "purchase", str(self.purchase_id),
                    Cancellation(reason="Void", cancellation_date=date(2026, 1, 2)), commit=False)

        with self.session() as reversal:
            self.AccountsService(reversal).reverse_transaction(str(transaction), str(self.company),
                TransactionReverseCreate(transaction_date=date(2026, 1, 3)), commit=False)
            blocker = reversal.execute(text("select pg_backend_pid()")).scalar_one()
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(cancel)
                try:
                    self.wait_blocked(ready.get(timeout=8), blocker)
                finally:
                    reversal.commit()
                with self.assertRaises(HTTPException) as error:
                    future.result(timeout=10)
                self.assertEqual(error.exception.status_code, 422)
                self.assertIn("reversal", error.exception.detail)
        with self.session() as db:
            self.assertEqual(db.execute(text("select status from purchases where id=:id"),
                                        {"id": self.purchase_id}).scalar_one(), "POSTED")
            result = cancel_document(db, str(self.company), "purchase", str(self.purchase_id),
                Cancellation(reason="Void", cancellation_date=date(2026, 1, 3)), commit=False)
            self.assertEqual(result["status"], "CANCELLED")

    def test_other_tenant_cannot_reverse_or_cancel_payment_purchase(self):
        from app.schemas.accounts import TransactionReverseCreate
        from app.services.document_cancellation import Cancellation, cancel_document

        self.pay("20", "tenant-reversal")
        transaction = self.transaction()
        other_owner = uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into tenant_users(id,company_id,email,display_name,password_hash)
                values(:id,:company,:email,'Other owner','test')"""),
                {"id": other_owner, "company": self.other, "email": f"{other_owner}@example.invalid"})
            conn.execute(text("""insert into tenant_memberships(company_id,user_id,role,is_active)
                values(:company,:user,'owner',true)"""), {"company": self.other, "user": other_owner})
        with self.assertRaises(HTTPException) as error:
            with self.session(self.other, other_owner) as db:
                self.AccountsService(db).reverse_transaction(str(transaction), str(self.other),
                    TransactionReverseCreate(transaction_date=date(2026, 1, 3)), commit=False)
        self.assertEqual(error.exception.status_code, 404)
        with self.assertRaises(HTTPException) as error:
            with self.session(self.other, other_owner) as db:
                cancel_document(db, str(self.other), "purchase", str(self.purchase_id),
                    Cancellation(reason="Void", cancellation_date=date(2026, 1, 3)), commit=False)
        self.assertEqual(error.exception.status_code, 404)
        with self.session() as db:
            row = db.execute(text("select status,amount_paid from purchases where id=:id"),
                             {"id": self.purchase_id}).one()
            self.assertEqual((row.status, row.amount_paid), ("POSTED", 20))
