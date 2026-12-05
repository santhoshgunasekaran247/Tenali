"""Adversarial collection checks on the runner-owned PostgreSQL cluster."""
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from datetime import date
from decimal import Decimal
import os
from queue import Queue
from threading import Barrier
import time
import unittest
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

import test_sales_gl_collections_postgres as support


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the isolated PostgreSQL runner")
class CollectionAdversarialOwnedPostgresTests(unittest.TestCase):
    session = support.SalesGLCollectionPostgresTests.session
    setUp = support.SalesGLCollectionPostgresTests.setUp
    collect = support.SalesGLCollectionPostgresTests.collect

    @classmethod
    def setUpClass(cls):
        support.SalesGLCollectionPostgresTests.setUpClass.__func__(cls)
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
            support.SalesGLCollectionPostgresTests.tearDownClass.__func__(cls)
            raise

    @classmethod
    def tearDownClass(cls):
        support.SalesGLCollectionPostgresTests.tearDownClass.__func__(cls)

    def transaction(self, payment):
        with self.session() as db:
            return db.execute(text("""select transaction_id from sales_collection_gl_links
                where company_id=:company and payment_id=:payment"""),
                {"company": self.company, "payment": payment["id"]}).scalar_one()

    def reverse(self, db, transaction, day=date(2026, 1, 3)):
        from app.schemas.accounts import TransactionReverseCreate
        return self.AccountsService(db).reverse_transaction(
            str(transaction), str(self.company), TransactionReverseCreate(transaction_date=day), commit=False)

    def wait_blocked(self, pid, blocker):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            with self.engine.connect() as observer:
                if blocker in observer.execute(text("select pg_blocking_pids(:pid)"), {"pid": pid}).scalar_one():
                    return
            time.sleep(0.02)
        self.fail("Writer did not block on the closing transaction")

    def test_collection_rejects_other_tenant_bank_without_posting(self):
        from app.schemas.collections import ReceivablePaymentCreate
        from app.services.collections_service import CollectionsService
        other_bank = uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into accounts(id,company_id,nickname,account_type)
                values(:id,:company,'Other bank','bank')"""), {"id": other_bank, "company": self.other})
        with self.assertRaises(HTTPException) as error:
            with self.session() as db:
                CollectionsService(db).collect_receivable(str(self.receivable_id), str(self.company),
                    ReceivablePaymentCreate(amount=Decimal("20"), account_id=other_bank, payment_mode="bank",
                        payment_date=date(2026, 1, 2), idempotency_key="foreign-bank"), commit=False)
        self.assertEqual(error.exception.status_code, 404)
        with self.session() as db:
            self.assertEqual(db.execute(text("select count(*) from receivable_payments")).scalar_one(), 0)
            self.assertEqual(db.execute(text("select count(*) from account_transactions")).scalar_one(), 0)
            self.assertEqual(db.execute(text("select amount_received from invoices where id=:id"),
                                        {"id": self.invoice_id}).scalar_one(), Decimal(0))
        payment = self.collect("20", "valid-bank-after-rejection")
        with self.session() as db:
            lines = db.execute(text("""select l.account_id,l.debit,l.credit from gl_lines l
                join account_transactions t on t.company_id=l.company_id and t.cash_gl_voucher_id=l.voucher_id
                where t.company_id=:company and t.source_type='receivable_payment' and t.source_id=:payment
                order by l.line_no"""), {"company": self.company, "payment": payment["id"]}).all()
            self.assertEqual(lines, [(self.cash_ledger, Decimal("20"), Decimal(0)),
                                     (self.ar, Decimal(0), Decimal("20"))])

    def test_reversal_waits_for_close_before_locking_source_and_rolls_back(self):
        from app.services.general_ledger import lock_ledger_period
        payment = self.collect("20", "reverse-close-race")
        transaction = self.transaction(payment)
        ready = Queue()

        def reverse():
            with self.session() as db:
                ready.put(db.execute(text("select pg_backend_pid()")).scalar_one())
                return self.reverse(db, transaction)

        with self.session() as closing:
            lock_ledger_period(closing, str(self.company))
            blocker = closing.execute(text("select pg_backend_pid()")).scalar_one()
            closing.execute(text("""insert into accounting_period_locks(company_id,period_start,period_end)
                values(:company,'2026-01-03','2026-01-03')"""), {"company": self.company})
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(reverse)
                try:
                    self.wait_blocked(ready.get(timeout=8), blocker)
                    with self.session() as observer:
                        observer.execute(text("set local lock_timeout='1s'"))
                        observer.execute(text("select id from receivables where id=:id for update"),
                                         {"id": self.receivable_id})
                    with self.assertRaises(FutureTimeout):
                        future.result(timeout=0.2)
                finally:
                    closing.commit()
                with self.assertRaises(HTTPException) as error:
                    future.result(timeout=10)
                self.assertEqual(error.exception.status_code, 422)
        with self.session() as db:
            self.assertEqual(db.execute(text("""select count(*) from account_transactions
                where company_id=:company and reversal_of_transaction_id=:transaction"""),
                {"company": self.company, "transaction": transaction}).scalar_one(), 0)
            self.assertEqual(db.execute(text("select amount_received from invoices where id=:id"),
                                        {"id": self.invoice_id}).scalar_one(), Decimal("20"))
            self.assertEqual(self.collect("20", "reverse-close-race")["id"], payment["id"])

    def test_closed_original_period_allows_later_reversal_and_cancellation(self):
        from app.services.document_cancellation import Cancellation, cancel_document
        payment = self.collect("20", "closed-original")
        transaction = self.transaction(payment)
        with self.engine.begin() as conn:
            conn.execute(text("""insert into accounting_period_locks(company_id,period_start,period_end)
                values(:company,'2026-01-01','2026-01-02')"""), {"company": self.company})
        with self.session() as db:
            reversal = self.reverse(db, transaction)
        with self.session() as db:
            result = cancel_document(db, str(self.company), "invoice", str(self.invoice_id),
                Cancellation(reason="Void", cancellation_date=date(2026, 1, 4)), commit=False)
            self.assertEqual(result["status"], "CANCELLED")
        with self.session() as db:
            lines = db.execute(text("""select l.account_id,l.debit,l.credit from gl_lines l
                join account_transactions t on t.company_id=l.company_id and t.cash_gl_voucher_id=l.voucher_id
                where t.company_id=:company and t.id=:id order by l.line_no"""),
                {"company": self.company, "id": reversal["reversal_transaction"]["id"]}).all()
            self.assertEqual(lines, [(self.cash_ledger, Decimal(0), Decimal("20")),
                                     (self.ar, Decimal("20"), Decimal(0))])
            self.assertEqual(db.execute(text("select amount_received from invoices where id=:id"),
                                        {"id": self.invoice_id}).scalar_one(), Decimal(0))

    def test_reversal_rejects_stale_repeatable_read_snapshot(self):
        from app.schemas.accounts import PeriodLockCreate
        transaction = self.transaction(self.collect("20", "stale-reversal"))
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
                self.AccountsService(closer).close_period(str(self.company), PeriodLockCreate(
                    period_start=date(2026, 1, 3), period_end=date(2026, 1, 3)))
            with self.assertRaises(HTTPException) as error:
                self.reverse(db, transaction)
            self.assertEqual(error.exception.status_code, 422)
            self.assertIn("READ COMMITTED", error.exception.detail)
            db.rollback()

    def test_concurrent_reversal_retries_create_one_reversal(self):
        transaction = self.transaction(self.collect("20", "concurrent-reversal"))
        barrier = Barrier(2, timeout=10)

        def reverse():
            with self.session() as db:
                barrier.wait()
                return self.reverse(db, transaction)["reversal_transaction"]["id"]

        with ThreadPoolExecutor(max_workers=2) as pool:
            ids = list(pool.map(lambda _: reverse(), range(2)))
        self.assertEqual(ids[0], ids[1])
        with self.session() as db:
            self.assertEqual(db.execute(text("""select count(*) from account_transactions
                where company_id=:company and reversal_of_transaction_id=:transaction"""),
                {"company": self.company, "transaction": transaction}).scalar_one(), 1)
            self.assertEqual(db.execute(text("select amount_received from invoices where id=:id"),
                                        {"id": self.invoice_id}).scalar_one(), Decimal(0))

    def test_direct_sql_cannot_mark_payment_reversed_without_reversal(self):
        payment = self.collect("20", "forged-reversal")
        with self.assertRaises(DBAPIError):
            with self.session() as db:
                db.execute(text("""update receivable_payments set reversed_at=now()
                    where company_id=:company and id=:payment"""),
                    {"company": self.company, "payment": payment["id"]})
        with self.session() as db:
            self.assertIsNone(db.execute(text("""select reversed_at from receivable_payments
                where company_id=:company and id=:payment"""),
                {"company": self.company, "payment": payment["id"]}).scalar_one())
        self.assertEqual(self.collect("20", "forged-reversal")["id"], payment["id"])

    def test_cancellation_waits_for_close_and_rejects_closed_date(self):
        from app.services.document_cancellation import Cancellation, cancel_document
        from app.services.general_ledger import lock_ledger_period
        transaction = self.transaction(self.collect("20", "cancel-close-race"))
        with self.session() as db:
            self.reverse(db, transaction)
        ready = Queue()

        def cancel():
            with self.session() as db:
                ready.put(db.execute(text("select pg_backend_pid()")).scalar_one())
                return cancel_document(db, str(self.company), "invoice", str(self.invoice_id),
                    Cancellation(reason="Void", cancellation_date=date(2026, 1, 4)), commit=False)

        with self.session() as closing:
            lock_ledger_period(closing, str(self.company))
            blocker = closing.execute(text("select pg_backend_pid()")).scalar_one()
            closing.execute(text("""insert into accounting_period_locks(company_id,period_start,period_end)
                values(:company,'2026-01-04','2026-01-04')"""), {"company": self.company})
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(cancel)
                try:
                    self.wait_blocked(ready.get(timeout=8), blocker)
                    with self.session() as observer:
                        observer.execute(text("set local lock_timeout='1s'"))
                        observer.execute(text("select id from invoices where id=:id for update"),
                                         {"id": self.invoice_id})
                finally:
                    closing.commit()
                with self.assertRaises(HTTPException) as error:
                    future.result(timeout=10)
                self.assertEqual(error.exception.status_code, 422)
        with self.session() as db:
            self.assertEqual(db.execute(text("select status from invoices where id=:id"),
                                        {"id": self.invoice_id}).scalar_one(), "POSTED")
            self.assertEqual(db.execute(text("""select count(*) from gl_vouchers
                where company_id=:company and source_type='sales_invoice_cancellation'"""),
                {"company": self.company}).scalar_one(), 0)

    def test_other_tenant_cannot_reverse_or_cancel_collection(self):
        from app.schemas.accounts import TransactionReverseCreate
        from app.services.document_cancellation import Cancellation, cancel_document
        payment = self.collect("20", "other-tenant")
        transaction = self.transaction(payment)
        other_owner = uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into tenant_users(id,company_id,email,display_name,password_hash)
                values(:id,:company,:email,'Other owner','test')"""),
                {"id": other_owner, "company": self.other, "email": f"{other_owner}@example.invalid"})
            conn.execute(text("""insert into tenant_memberships(company_id,user_id,role,is_active)
                values(:company,:user,'owner',true)"""), {"company": self.other, "user": other_owner})
        for action in ("reverse", "cancel"):
            with self.subTest(action=action), self.assertRaises(HTTPException) as error:
                with self.session(self.other, other_owner) as db:
                    if action == "reverse":
                        self.AccountsService(db).reverse_transaction(str(transaction), str(self.other),
                            TransactionReverseCreate(transaction_date=date(2026, 1, 3)), commit=False)
                    else:
                        cancel_document(db, str(self.other), "invoice", str(self.invoice_id),
                            Cancellation(reason="Void", cancellation_date=date(2026, 1, 4)), commit=False)
            self.assertEqual(error.exception.status_code, 404)
        self.assertEqual(self.collect("20", "other-tenant")["id"], payment["id"])
