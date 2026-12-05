"""Experimental, unwired transfer integration on a fresh disposable database.

The test commits fixtures for concurrency. It deliberately does not delete them:
discard the entire dedicated loopback cluster after running it.
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import date
from decimal import Decimal
import os
from pathlib import Path
from queue import Queue
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from dotenv import dotenv_values
from fastapi import HTTPException
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from test_general_ledger_postgres import validated_test_url
from app.schemas.inventory import StockTransferCreate
from app.services.inventory_service import InventoryService
from app.services import inventory_valuation as math
from app.services import inventory_valuation_store as valuation
from app.services.inventory_valuation_transfer import transfer_with_valuation

API_DIR = Path(__file__).resolve().parents[1]
URL_ENV = "TENALI_INVENTORY_TRANSFER_TEST_DATABASE_URL"


class TransferExperimentPostgresTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if os.environ.get("TENALI_INVENTORY_TRANSFER_EXPERIMENT") != "1":
            raise unittest.SkipTest("Explicit disposable transfer experiment opt-in required")
        raw = os.environ.get(URL_ENV)
        if not raw:
            raise unittest.SkipTest(f"{URL_ENV} is not set")
        app_env = dotenv_values(API_DIR / ".env")
        url, hostaddr = validated_test_url(raw, [os.environ.get("DATABASE_URL"), app_env.get("DATABASE_URL")])
        cls.engine = create_engine(url, pool_size=8, connect_args={
            "hostaddr": hostaddr, "options": "-cstatement_timeout=15000",
        })
        try:
            with cls.engine.connect() as conn:
                safe = conn.execute(text("""select not rolsuper and not rolbypassrls from pg_roles
                    where rolname='tenali_runtime'""")).scalar_one_or_none()
                member = conn.execute(text("""select current_user <> 'tenali_runtime'
                    and pg_has_role(current_user,'tenali_runtime','MEMBER')""")).scalar_one()
                if safe is not True or not member:
                    raise RuntimeError("Dedicated test user needs non-superuser tenali_runtime membership")
                if conn.execute(text("select count(*) from companies")).scalar_one() != 0:
                    raise RuntimeError("Transfer tests require a freshly migrated database with no companies")
        except BaseException:
            cls.engine.dispose()
            raise

    @classmethod
    def tearDownClass(cls):
        cls.engine.dispose()

    def setUp(self):
        self.company, self.other, self.product, self.store_a, self.store_b = (uuid4() for _ in range(5))
        with self.engine.begin() as conn:
            conn.execute(text("""insert into companies(id,company_name,gst_registered)
                values(:a,'Transfer experiment',false),(:b,'Other tenant',false)"""),
                {"a": self.company, "b": self.other})
            conn.execute(text("""insert into products(id,company_id,portal_product_id,name)
                values(:id,:company,:portal,'Test item')"""),
                {"id": self.product, "company": self.company, "portal": str(uuid4())})
            conn.execute(text("""insert into stores(id,company_id,code,name,kind,holds_stock,is_default)
                values(:a,:company,'ONE','Source','warehouse',true,true),
                      (:b,:company,'TWO','Target','warehouse',true,false)"""),
                {"a": self.store_a, "b": self.store_b, "company": self.company})
            conn.execute(text("""insert into stock_balances(company_id,store_id,product_id,quantity)
                values(:company,:a,:product,3),(:company,:b,:product,0)"""),
                {"company": self.company, "a": self.store_a, "b": self.store_b, "product": self.product})
        self.pool_a = math.Pool(self.company, self.store_a, self.product)
        self.pool_b = math.Pool(self.company, self.store_b, self.product)
        self.day = date(2026, 1, 2)
        with self.session(self.company) as db:
            valuation.post_opening(db, self.pool_a, valuation.Source("opening", "a", "1"),
                                   date(2026, 1, 1), "3", "10")
            valuation.post_opening(db, self.pool_b, valuation.Source("opening", "b", "1"),
                                   date(2026, 1, 1), "0", "0")

    @contextmanager
    def session(self, company):
        with Session(self.engine) as db:
            db.info.update(tenant_context={"company_id": str(company), "role": "owner"}, tenali_managed_schema=True)
            try:
                db.execute(text("set local role tenali_runtime"))
                db.execute(text("select set_config('app.tenant_id',:company,true)"), {"company": str(company)})
                yield db
                db.commit()
            except BaseException:
                db.rollback()
                raise

    def payload(self, key="transfer-test-key", qty="1"):
        return StockTransferCreate(from_store_id=self.store_a, to_store_id=self.store_b,
                                   idempotency_key=key, transfer_date=self.day, notes="test",
                                   lines=[{"product_id": self.product, "quantity": qty}])

    def service(self, db):
        return InventoryService(db, str(self.company))

    def assert_state(self, db, quantities, values, movement_count):
        balances = [valuation.get_balance(db, pool) for pool in (self.pool_a, self.pool_b)]
        actual = [db.execute(text("""select quantity from stock_balances where company_id=:company
            and store_id=:store and product_id=:product and variant_id is null"""),
            {"company": self.company, "store": p.store_id, "product": self.product}).scalar_one()
            for p in (self.pool_a, self.pool_b)]
        self.assertEqual(actual, list(quantities))
        self.assertEqual([b["quantity"] for b in balances], list(quantities))
        self.assertEqual([b["value"] for b in balances], list(values))
        count = db.execute(text("select count(*) from stock_movements where company_id=:company"),
                           {"company": self.company}).scalar_one()
        self.assertEqual(count, movement_count)

    def test_transfer_writes_both_stock_movements_and_exact_cost_events(self):
        with self.session(self.company) as db:
            result = transfer_with_valuation(self.service(db), self.payload())
            self.assert_state(db, (Decimal("2"), Decimal("1")), (Decimal("6.67"), Decimal("3.33")), 2)
            rows = db.execute(text("""select e.kind,e.value from inventory_valuation_events e
                join inventory_valuation_requests r on r.id=e.request_id and r.company_id=e.company_id
                where r.company_id=:company and r.source_type='stock_transfer' and r.source_id=:id"""),
                {"company": self.company, "id": str(result["id"])}).all()
            self.assertEqual({(kind, value) for kind, value in rows},
                             {("ISSUE", Decimal("3.33")), ("RECEIPT", Decimal("3.33"))})
        with self.session(self.other) as db:
            self.assertEqual(db.execute(text("select count(*) from stock_movements")).scalar_one(), 0)
            self.assertEqual(db.execute(text("select count(*) from inventory_valuation_events")).scalar_one(), 0)

    def test_failed_valuation_rolls_back_operational_transfer(self):
        with self.session(self.company) as db:
            with patch("app.services.inventory_valuation_transfer.valuation.post_transfer",
                       side_effect=RuntimeError("simulated failure")):
                with self.assertRaises(RuntimeError):
                    transfer_with_valuation(self.service(db), self.payload())
            self.assert_state(db, (Decimal("3"), Decimal("0")), (Decimal("10"), Decimal("0")), 0)
            self.assertEqual(db.execute(text("select count(*) from stock_transfers where company_id=:company"),
                                        {"company": self.company}).scalar_one(), 0)
            self.assertEqual(db.execute(text("select count(*) from posting_requests where company_id=:company"),
                                        {"company": self.company}).scalar_one(), 0)

    def test_missing_opening_and_stock_mismatch_fail_without_transfer(self):
        extra_store = uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into stores(id,company_id,code,name,kind,holds_stock,is_default)
                values(:id,:company,'THR','Third','warehouse',true,false)"""),
                {"id": extra_store, "company": self.company})
        with self.session(self.company) as db:
            with self.assertRaises(HTTPException):
                transfer_with_valuation(self.service(db), self.payload().model_copy(update={"to_store_id": extra_store}))
            db.execute(text("""update stock_balances set quantity=4 where company_id=:company
                and store_id=:store and product_id=:product"""),
                {"company": self.company, "store": self.store_a, "product": self.product})
            with self.assertRaises(HTTPException):
                transfer_with_valuation(self.service(db), self.payload())
            self.assertEqual(db.execute(text("select count(*) from stock_transfers where company_id=:company"),
                                        {"company": self.company}).scalar_one(), 0)

    def test_multiline_failure_rolls_back_first_valuation_and_all_movements(self):
        product = uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into products(id,company_id,portal_product_id,name)
                values(:id,:company,:portal,'Second item')"""),
                {"id": product, "company": self.company, "portal": str(uuid4())})
            conn.execute(text("""insert into stock_balances(company_id,store_id,product_id,quantity)
                values(:company,:a,:product,2),(:company,:b,:product,0)"""),
                {"company": self.company, "a": self.store_a, "b": self.store_b, "product": product})
        with self.session(self.company) as db:
            for pool, quantity, value, name in (
                (math.Pool(self.company, self.store_a, product), "2", "8", "a2"),
                (math.Pool(self.company, self.store_b, product), "0", "0", "b2"),
            ):
                valuation.post_opening(db, pool, valuation.Source("opening", name, "1"),
                                       date(2026, 1, 1), quantity, value)
        payload = self.payload().model_copy(update={"lines": self.payload().lines + [
            self.payload().lines[0].model_copy(update={"product_id": product})]})
        real_post, call_count = valuation.post_transfer, 0

        def fail_second(*args):
            nonlocal call_count
            call_count += 1
            if call_count == 2:
                raise RuntimeError("second valuation failed")
            return real_post(*args)

        with self.session(self.company) as db:
            with patch("app.services.inventory_valuation_transfer.valuation.post_transfer", side_effect=fail_second):
                with self.assertRaises(RuntimeError):
                    transfer_with_valuation(self.service(db), payload)
            self.assertEqual(call_count, 2)
            self.assert_state(db, (Decimal("3"), Decimal("0")), (Decimal("10"), Decimal("0")), 0)
            rows = db.execute(text("""select store_id,quantity from stock_balances
                where company_id=:company and product_id=:product"""),
                {"company": self.company, "product": product}).all()
            self.assertEqual(dict(rows), {self.store_a: Decimal("2"), self.store_b: Decimal("0")})
            self.assertEqual(db.execute(text("""select count(*) from inventory_valuation_requests
                where company_id=:company and source_type='stock_transfer'"""),
                {"company": self.company}).scalar_one(), 0)

    def test_legacy_replay_missing_valuation_is_not_backfilled(self):
        with self.session(self.company) as db:
            service = self.service(db)
            service.transfer_stock(self.payload(), commit=False)
            with self.assertRaises(HTTPException) as error:
                transfer_with_valuation(service, self.payload())
            self.assertEqual(error.exception.status_code, 409)
            count = db.execute(text("""select count(*) from inventory_valuation_requests
                where company_id=:company and source_type='stock_transfer'"""),
                {"company": self.company}).scalar_one()
            self.assertEqual(count, 0)

    def test_closed_period_and_cross_tenant_fail_without_mutation(self):
        with self.session(self.company) as db:
            db.execute(text("""insert into accounting_period_locks(company_id,period_start,period_end,is_active)
                values(:company,:day,:day,true)"""), {"company": self.company, "day": self.day})
        with self.session(self.company) as db:
            with self.assertRaises(HTTPException):
                transfer_with_valuation(self.service(db), self.payload())
            self.assert_state(db, (Decimal("3"), Decimal("0")), (Decimal("10"), Decimal("0")), 0)
        with self.session(self.other) as db:
            service = object.__new__(InventoryService)
            service.company_id, service.db = str(self.company), db
            with self.assertRaises(HTTPException) as error:
                transfer_with_valuation(service, self.payload())
            self.assertEqual(error.exception.status_code, 403)

    def test_concurrent_replay_waits_and_writes_only_once(self):
        ready = Queue()

        def replay():
            with self.session(self.company) as db:
                ready.put(db.execute(text("select pg_backend_pid()")).scalar_one())
                return transfer_with_valuation(self.service(db), self.payload())

        with self.session(self.company) as holder:
            first = transfer_with_valuation(self.service(holder), self.payload())
            blocker = holder.execute(text("select pg_backend_pid()")).scalar_one()
            with ThreadPoolExecutor(max_workers=1) as executor:
                future = executor.submit(replay)
                try:
                    pid = ready.get(timeout=8)
                    deadline = time.monotonic() + 8
                    while time.monotonic() < deadline:
                        with self.engine.connect() as conn:
                            waiting = conn.execute(text("select pg_blocking_pids(:pid)"), {"pid": pid}).scalar_one()
                        if blocker in waiting:
                            break
                        time.sleep(0.02)
                    else:
                        self.fail("Concurrent replay did not block on the first transaction")
                finally:
                    holder.commit()
                second = future.result(timeout=12)
        self.assertEqual(str(first["id"]), str(second["id"]))
        with self.session(self.company) as db:
            self.assert_state(db, (Decimal("2"), Decimal("1")), (Decimal("6.67"), Decimal("3.33")), 2)
            self.assertEqual(db.execute(text("select count(*) from stock_transfers where company_id=:company"),
                                        {"company": self.company}).scalar_one(), 1)

    def test_concurrent_retry_after_rollback_posts_once(self):
        ready = Queue()

        def retry():
            with self.session(self.company) as db:
                ready.put(db.execute(text("select pg_backend_pid()")).scalar_one())
                return transfer_with_valuation(self.service(db), self.payload())

        with self.session(self.company) as holder:
            abandoned = transfer_with_valuation(self.service(holder), self.payload())
            blocker = holder.execute(text("select pg_backend_pid()")).scalar_one()
            with ThreadPoolExecutor(max_workers=1) as executor:
                future = executor.submit(retry)
                try:
                    pid = ready.get(timeout=8)
                    deadline = time.monotonic() + 8
                    while time.monotonic() < deadline:
                        with self.engine.connect() as conn:
                            waiting = conn.execute(text("select pg_blocking_pids(:pid)"), {"pid": pid}).scalar_one()
                        if blocker in waiting:
                            break
                        time.sleep(0.02)
                    else:
                        self.fail("Concurrent retry did not block on the first transaction")
                finally:
                    holder.rollback()
                committed = future.result(timeout=12)
        self.assertNotEqual(str(abandoned["id"]), str(committed["id"]))
        with self.session(self.company) as db:
            self.assert_state(db, (Decimal("2"), Decimal("1")), (Decimal("6.67"), Decimal("3.33")), 2)
            self.assertEqual(db.execute(text("select count(*) from stock_transfers where company_id=:company"),
                                        {"company": self.company}).scalar_one(), 1)
