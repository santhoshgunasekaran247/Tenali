"""Manual inventory adjustment and period-close races on the owned test cluster."""
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from datetime import date
from decimal import Decimal
import os
from queue import Queue
import time
import unittest
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.orm import Session

import test_borrowing_gl_review_postgres as support


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the isolated PostgreSQL runner")
class PeriodCloseOwnedPostgresTests(unittest.TestCase):
    revision_target = "084_purchase_gl_payments"
    session = support.BorrowingGLReviewPostgresTests.session

    @classmethod
    def setUpClass(cls):
        support.BorrowingGLReviewPostgresTests.setUpClass.__func__(cls)

    @classmethod
    def tearDownClass(cls):
        support.BorrowingGLReviewPostgresTests.tearDownClass.__func__(cls)

    def setUp(self):
        support.BorrowingGLReviewPostgresTests.setUp(self)
        self.product = uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into products(id,company_id,portal_product_id,name)
                values(:id,:company,:portal,'Period race product')"""),
                {"id": self.product, "company": self.company, "portal": str(uuid4())})
            self.store = conn.execute(text(
                "select id from stores where company_id=:company and is_default"
            ), {"company": self.company}).scalar_one()

    def adjustment(self, db):
        from app.schemas.inventory import StockAdjustment
        from app.services.inventory_service import InventoryService
        return InventoryService(db, str(self.company)).adjust_stock(
            str(self.product), StockAdjustment(store_id=self.store, direction="IN",
                                               quantity=Decimal("1"), notes="period race"),
            commit=False)

    def close(self, db):
        from app.schemas.accounts import PeriodLockCreate
        from app.services.accounts_service import AccountsService
        return AccountsService(db).close_period(
            str(self.company), PeriodLockCreate(period_start=date.today(), period_end=date.today()))

    def wait_for_blocker(self, pid, blocker):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            with self.engine.connect() as observer:
                if blocker in observer.execute(text("select pg_blocking_pids(:pid)"), {"pid": pid}).scalar_one():
                    return
            time.sleep(0.02)
        self.fail("Expected transaction did not block on the period lock")

    def test_close_waits_for_adjustment_to_commit(self):
        ready = Queue()
        def close():
            with self.session() as db:
                ready.put(db.execute(text("select pg_backend_pid()")).scalar_one())
                return self.close(db)

        with self.session() as adjustment:
            self.adjustment(adjustment)
            blocker = adjustment.execute(text("select pg_backend_pid()")).scalar_one()
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(close)
                try:
                    self.wait_for_blocker(ready.get(timeout=8), blocker)
                    with self.assertRaises(FutureTimeout):
                        future.result(timeout=0.2)
                finally:
                    adjustment.commit()
                future.result(timeout=10)
        with self.session() as db:
            self.assertEqual(db.execute(text("""select count(*) from stock_movements
                where company_id=:company and product_id=:product"""),
                {"company": self.company, "product": self.product}).scalar_one(), 1)
            with self.assertRaises(HTTPException) as error:
                self.adjustment(db)
            self.assertEqual(error.exception.status_code, 422)

    def test_adjustment_waits_for_close_without_locking_product_then_rejects(self):
        from app.services import general_ledger
        ready = Queue()
        def adjust():
            with self.session() as db:
                ready.put(db.execute(text("select pg_backend_pid()")).scalar_one())
                self.adjustment(db)

        with self.session() as closer:
            general_ledger.lock_ledger_period(closer, str(self.company))
            blocker = closer.execute(text("select pg_backend_pid()")).scalar_one()
            closer.execute(text("""insert into accounting_period_locks(company_id,period_start,period_end,is_active)
                values(:company,:day,:day,true)"""), {"company": self.company, "day": date.today()})
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(adjust)
                try:
                    self.wait_for_blocker(ready.get(timeout=8), blocker)
                    with self.session() as observer:
                        observer.execute(text("set local lock_timeout='1s'"))
                        observer.execute(text("select id from products where id=:id for update"), {"id": self.product})
                finally:
                    closer.commit()
                with self.assertRaises(HTTPException) as error:
                    future.result(timeout=10)
                self.assertEqual(error.exception.status_code, 422)
        with self.session() as db:
            self.assertEqual(db.execute(text("""select count(*) from stock_movements
                where company_id=:company and product_id=:product"""),
                {"company": self.company, "product": self.product}).scalar_one(), 0)

    def test_repeatable_read_adjustment_rejects_stale_period_snapshot(self):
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
                self.adjustment(db)
            self.assertEqual(error.exception.status_code, 422)
            self.assertIn("READ COMMITTED", error.exception.detail)
            db.rollback()

    def test_manual_adjustment_retry_remains_idempotent(self):
        from app.schemas.inventory import StockAdjustment
        from app.services.inventory_service import InventoryService

        payload = StockAdjustment(store_id=self.store, direction="IN", quantity=Decimal("1"),
                                  notes="Retry test", idempotency_key="manual-stock-retry")
        for _ in range(2):
            with self.session() as db:
                InventoryService(db, str(self.company)).adjust_stock(str(self.product), payload)
        with self.session() as db:
            self.assertEqual(db.execute(text("""select count(*) from stock_movements
                where company_id=:company and product_id=:product"""),
                {"company": self.company, "product": self.product}).scalar_one(), 1)
            self.assertEqual(db.execute(text("""select quantity from stock_balances
                where company_id=:company and product_id=:product and store_id=:store"""),
                {"company": self.company, "product": self.product, "store": self.store}).scalar_one(), Decimal(1))

    def transfer_setup(self):
        from app.schemas.inventory import StockTransferCreate, StockTransferLine
        with self.engine.begin() as conn:
            target = conn.execute(text("""insert into stores(company_id,code,name,kind,holds_stock)
                values(:company,'OTHER','Other','offline',true) returning id"""),
                {"company": self.company}).scalar_one()
            conn.execute(text("""insert into stock_balances(company_id,store_id,product_id,quantity)
                values(:company,:store,:product,10)"""),
                {"company": self.company, "store": self.store, "product": self.product})
        return StockTransferCreate(from_store_id=self.store, to_store_id=target, transfer_date=date.today(),
            notes="Period race transfer", idempotency_key="period-transfer-test",
            lines=[StockTransferLine(product_id=self.product, quantity=Decimal("1"))])

    def test_close_waits_for_stock_transfer_and_retry_works_after_close(self):
        from app.services.inventory_service import InventoryService
        payload = self.transfer_setup()
        ready = Queue()
        def close():
            with self.session() as db:
                ready.put(db.execute(text("select pg_backend_pid()")).scalar_one())
                self.close(db)
        with self.session() as writer:
            result = InventoryService(writer, str(self.company)).transfer_stock(payload, commit=False)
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
        with self.session() as db:
            replay = InventoryService(db, str(self.company)).transfer_stock(payload, commit=False)
            self.assertEqual(str(replay["id"]), str(result["id"]))
            self.assertEqual(db.execute(text("""select count(*) from stock_transfers
                where company_id=:company"""), {"company": self.company}).scalar_one(), 1)

    def test_transfer_waits_for_close_without_product_lock_and_rejects(self):
        from app.services import general_ledger
        from app.services.inventory_service import InventoryService
        payload = self.transfer_setup()
        ready = Queue()
        def transfer():
            with self.session() as db:
                ready.put(db.execute(text("select pg_backend_pid()")).scalar_one())
                InventoryService(db, str(self.company)).transfer_stock(payload, commit=False)
        with self.session() as closer:
            general_ledger.lock_ledger_period(closer, str(self.company))
            blocker = closer.execute(text("select pg_backend_pid()")).scalar_one()
            closer.execute(text("""insert into accounting_period_locks(company_id,period_start,period_end,is_active)
                values(:company,:day,:day,true)"""), {"company": self.company, "day": date.today()})
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(transfer)
                try:
                    self.wait_for_blocker(ready.get(timeout=8), blocker)
                    with self.session() as observer:
                        observer.execute(text("set local lock_timeout='1s'"))
                        observer.execute(text("select id from products where id=:id for update"), {"id": self.product})
                finally:
                    closer.commit()
                with self.assertRaises(HTTPException) as error:
                    future.result(timeout=10)
                self.assertEqual(error.exception.status_code, 422)
        with self.session() as db:
            self.assertEqual(db.execute(text("select count(*) from stock_transfers where company_id=:company"),
                                        {"company": self.company}).scalar_one(), 0)

    def test_repeatable_read_transfer_rejects_stale_period_snapshot(self):
        from app.services.inventory_service import InventoryService
        payload = self.transfer_setup()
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
                InventoryService(db, str(self.company)).transfer_stock(payload, commit=False)
            self.assertEqual(error.exception.status_code, 422)
            self.assertIn("READ COMMITTED", error.exception.detail)
            db.rollback()

    def test_transfer_reversal_waits_for_close_and_rejects(self):
        from app.services import general_ledger
        from app.services.inventory_service import InventoryService
        payload = self.transfer_setup()
        with self.session() as db:
            original = InventoryService(db, str(self.company)).transfer_stock(payload, commit=False)
        ready = Queue()
        def reverse():
            with self.session() as db:
                ready.put(db.execute(text("select pg_backend_pid()")).scalar_one())
                InventoryService(db, str(self.company)).reverse_transfer(str(original["id"]), "Return", commit=False)
        with self.session() as closer:
            general_ledger.lock_ledger_period(closer, str(self.company))
            blocker = closer.execute(text("select pg_backend_pid()")).scalar_one()
            closer.execute(text("""insert into accounting_period_locks(company_id,period_start,period_end,is_active)
                values(:company,:day,:day,true)"""), {"company": self.company, "day": date.today()})
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(reverse)
                try:
                    self.wait_for_blocker(ready.get(timeout=8), blocker)
                finally:
                    closer.commit()
                with self.assertRaises(HTTPException) as error:
                    future.result(timeout=10)
                self.assertEqual(error.exception.status_code, 422)
        with self.session() as db:
            self.assertEqual(db.execute(text("select count(*) from stock_transfers where company_id=:company"),
                                        {"company": self.company}).scalar_one(), 1)
