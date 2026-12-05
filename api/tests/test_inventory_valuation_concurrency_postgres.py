"""Opt-in concurrency tests for a disposable loopback-only PostgreSQL cluster.

These tests commit a uniquely named schema and test records. They intentionally
do not drop it; discard the dedicated cluster after running them.
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import date
from decimal import Decimal
import importlib.util
import os
from pathlib import Path
from queue import Queue
import time
import unittest
from uuid import uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
from dotenv import dotenv_values
from fastapi import HTTPException
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from test_general_ledger_postgres import validated_test_url
from app.schemas.accounts import PeriodLockCreate
from app.services.accounts_service import AccountsService
from app.services.general_ledger import lock_ledger_period
from app.services import inventory_valuation as math
from app.services import inventory_valuation_store as store

API_DIR = Path(__file__).resolve().parents[1]
URL_ENV = "TENALI_INVENTORY_TEST_DATABASE_URL"


class ValuationConcurrencyPostgresTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if os.environ.get("TENALI_INVENTORY_CONCURRENCY_TEST") != "1":
            raise unittest.SkipTest("Explicit disposable-cluster concurrency opt-in required")
        raw = os.environ.get(URL_ENV)
        if not raw:
            raise unittest.SkipTest(f"{URL_ENV} is not set")
        app_env = dotenv_values(API_DIR / ".env")
        url, hostaddr = validated_test_url(raw, [os.environ.get("DATABASE_URL"), app_env.get("DATABASE_URL")])
        cls.schema = "tenali_valuation_concurrency_" + uuid4().hex
        setup = create_engine(url, connect_args={"hostaddr": hostaddr, "options": "-cstatement_timeout=15000"})
        try:
            with setup.begin() as conn:
                safe = conn.execute(text("""select not rolsuper and not rolbypassrls
                    from pg_roles where rolname='tenali_runtime'""")).scalar_one_or_none()
                member = conn.execute(text("""select current_user <> 'tenali_runtime'
                    and pg_has_role(current_user,'tenali_runtime','MEMBER')""")).scalar_one()
                if safe is not True or not member:
                    raise RuntimeError("Dedicated test user needs non-superuser tenali_runtime membership")
                conn.exec_driver_sql(f'create schema "{cls.schema}"')
                conn.exec_driver_sql(f'grant usage on schema "{cls.schema}" to tenali_runtime')
                conn.exec_driver_sql(f'set local search_path to "{cls.schema}",public')
                conn.exec_driver_sql("""
                    create table companies(id uuid primary key);
                    create table tenant_users(id uuid primary key);
                    create table products(id uuid primary key, company_id uuid not null, unique(company_id,id));
                    create table product_variants(id uuid primary key, product_id uuid references products(id));
                    create table stores(id uuid primary key, company_id uuid not null, holds_stock boolean not null,
                                        unique(company_id,id));
                    create table accounting_period_locks(
                        id uuid primary key default gen_random_uuid(), company_id uuid not null,
                        period_start date not null, period_end date not null, reason text, closed_by text,
                        is_active boolean not null default true, created_at timestamptz not null default now(),
                        reopened_at timestamptz, reopened_by text, reopen_reason text
                    );
                    create function tenali_current_company() returns uuid language sql stable as $$
                        select nullif(current_setting('app.tenant_id',true),'')::uuid
                    $$;
                    grant select on products,product_variants,stores to tenali_runtime;
                    grant select,insert,update on accounting_period_locks to tenali_runtime;
                """)
                spec = importlib.util.spec_from_file_location(
                    "inventory_concurrency_migration", API_DIR / "alembic" / "versions" / "071_inventory_valuation.py")
                migration = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(migration)
                with Operations.context(MigrationContext.configure(conn)):
                    migration.upgrade()
        finally:
            setup.dispose()
        cls.engine = create_engine(url, pool_size=8, connect_args={
            "hostaddr": hostaddr, "options": f"-csearch_path={cls.schema},public -cstatement_timeout=15000",
        })

    @classmethod
    def tearDownClass(cls):
        cls.engine.dispose()

    def setUp(self):
        self.company, self.other, self.product, self.other_product = (uuid4() for _ in range(4))
        self.a, self.b, self.c, self.other_store = (uuid4() for _ in range(4))
        self.day = date(2026, 1, 2)
        self.pool_a = math.Pool(self.company, self.a, self.product)
        self.pool_b = math.Pool(self.company, self.b, self.product)
        self.pool_c = math.Pool(self.company, self.c, self.product)
        self.other_pool = math.Pool(self.other, self.other_store, self.other_product)
        with self.engine.begin() as conn:
            conn.execute(text("insert into companies values(:a),(:b)"), {"a": self.company, "b": self.other})
            conn.execute(text("insert into products values(:a,:company),(:b,:other)"),
                         {"a": self.product, "company": self.company, "b": self.other_product, "other": self.other})
            conn.execute(text("""insert into stores values
                (:a,:company,true),(:b,:company,true),(:c,:company,true),(:d,:other,true)"""),
                {"a": self.a, "b": self.b, "c": self.c, "company": self.company,
                 "d": self.other_store, "other": self.other})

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

    def source(self, name):
        return store.Source("concurrency_test", name, "1")

    def open(self, db, pool, name, qty, value):
        return store.post_opening(db, pool, self.source(name), date(2026, 1, 1), qty, value)

    def worker(self, company, ready, action):
        try:
            with self.session(company) as db:
                ready.put(db.execute(text("select pg_backend_pid()")).scalar_one())
                return action(db)
        except HTTPException as error:
            return error

    def wait_blocked(self, waiting_pid, blocker_pid):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            with self.engine.connect() as conn:
                blocked_by = conn.execute(text("select pg_blocking_pids(:pid)"), {"pid": waiting_pid}).scalar_one()
            if blocker_pid in blocked_by:
                return
            time.sleep(0.02)
        self.fail(f"Backend {waiting_pid} did not block on backend {blocker_pid}")

    def race(self, holder, action, company=None):
        blocker_pid = holder.execute(text("select pg_backend_pid()")).scalar_one()
        ready = Queue()
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(self.worker, company or self.company, ready, action)
            try:
                self.wait_blocked(ready.get(timeout=8), blocker_pid)
            finally:
                holder.commit()
            return future.result(timeout=12)

    def test_simultaneous_first_openings_and_tenant_isolation(self):
        with self.session(self.company) as holder:
            self.open(holder, self.pool_a, "first", "3", "10")
            second = self.race(holder, lambda db: self.open(db, self.pool_a, "second", "3", "20"))
        self.assertIsInstance(second, HTTPException)
        self.assertEqual(second.status_code, 422)
        with self.session(self.company) as db:
            balance = store.get_balance(db, self.pool_a)
            self.assertEqual((balance["quantity"], balance["value"], balance["sequence"]),
                             (Decimal("3.000"), Decimal("10.00"), 1))
            self.assertEqual(db.execute(text("select count(*) from inventory_valuation_events")).scalar_one(), 1)
        with self.session(self.other) as db:
            self.assertEqual(db.execute(text("select count(*) from inventory_valuation_events")).scalar_one(), 0)
            self.open(db, self.other_pool, "first", "1", "99")
        with self.session(self.company) as db:
            self.assertEqual(db.execute(text("select count(*) from inventory_valuation_events")).scalar_one(), 1)

    def test_same_source_replay_waits_for_commit(self):
        with self.session(self.company) as db:
            self.open(db, self.pool_a, "opening", "2", "10")
        with self.session(self.company) as holder:
            first = store.post_receipt(holder, self.pool_a, self.source("receipt"), self.day, "1", "4")
            replay = self.race(holder, lambda db: store.post_receipt(
                db, self.pool_a, self.source("receipt"), self.day, "1.000", "4.00"))
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["id"], first["id"])
        self.assertEqual(replay["events"], first["events"])
        with self.session(self.company) as db:
            result = store.get_balance(db, self.pool_a)
            self.assertEqual((result["quantity"], result["value"], result["sequence"]),
                             (Decimal("3.000"), Decimal("14.00"), 2))
            with self.assertRaises(HTTPException) as error:
                store.post_receipt(db, self.pool_a, self.source("receipt"), self.day, "1", "5")
            self.assertEqual(error.exception.status_code, 409)

    def test_tenants_post_same_source_concurrently_without_cross_visibility(self):
        ready = Queue()
        with self.session(self.company) as holder:
            first = self.open(holder, self.pool_a, "shared-source", "3", "10")
            with ThreadPoolExecutor(max_workers=1) as executor:
                future = executor.submit(self.worker, self.other, ready, lambda db: self.open(
                    db, self.other_pool, "shared-source", "1", "99"))
                ready.get(timeout=8)
                other = future.result(timeout=8)
            self.assertNotEqual(first["id"], other["id"])
            self.assertEqual(holder.execute(text("select count(*) from inventory_valuation_events")).scalar_one(), 1)
        with self.session(self.other) as db:
            self.assertEqual(db.execute(text("select count(*) from inventory_valuation_events")).scalar_one(), 1)
            self.assertEqual(store.get_balance(db, self.other_pool)["value"], Decimal("99.00"))
        with self.session(self.company) as db:
            self.assertEqual(store.get_balance(db, self.pool_a)["value"], Decimal("10.00"))

    def test_competing_transfers_cannot_oversell_and_conserve_value(self):
        with self.session(self.company) as db:
            self.open(db, self.pool_a, "a", "3", "10")
            self.open(db, self.pool_b, "b", "0", "0")
            self.open(db, self.pool_c, "c", "0", "0")
        with self.session(self.company) as holder:
            first = store.post_transfer(holder, self.pool_a, self.pool_b, self.source("transfer-b"), self.day, "2")
            second = self.race(holder, lambda db: store.post_transfer(
                db, self.pool_a, self.pool_c, self.source("transfer-c"), self.day, "2"))
        self.assertIsInstance(second, HTTPException)
        self.assertEqual(second.status_code, 422)
        self.assertEqual({e["value"] for e in first["events"]}, {Decimal("6.67")})
        with self.session(self.company) as db:
            balances = [store.get_balance(db, pool) for pool in (self.pool_a, self.pool_b, self.pool_c)]
            self.assertEqual([(b["quantity"], b["value"]) for b in balances],
                             [(Decimal("1.000"), Decimal("3.33")), (Decimal("2.000"), Decimal("6.67")),
                              (Decimal("0.000"), Decimal("0.00"))])
            self.assertEqual(sum(b["value"] for b in balances), Decimal("10.00"))

    def test_opposite_direction_transfers_serialize_and_conserve_value(self):
        with self.session(self.company) as db:
            self.open(db, self.pool_a, "a", "3", "10")
            self.open(db, self.pool_b, "b", "3", "9")
        with self.session(self.company) as holder:
            first = store.post_transfer(holder, self.pool_a, self.pool_b, self.source("a-b"), self.day, "1")
            second = self.race(holder, lambda db: store.post_transfer(
                db, self.pool_b, self.pool_a, self.source("b-a"), self.day, "1"))
        self.assertEqual({e["value"] for e in first["events"]}, {Decimal("3.33")})
        self.assertEqual({e["value"] for e in second["events"]}, {Decimal("3.08")})
        with self.session(self.company) as db:
            a, b = [store.get_balance(db, pool) for pool in (self.pool_a, self.pool_b)]
            self.assertEqual((a["quantity"], a["value"]), (Decimal("3.000"), Decimal("9.75")))
            self.assertEqual((b["quantity"], b["value"]), (Decimal("3.000"), Decimal("9.25")))
            self.assertEqual(a["value"] + b["value"], Decimal("19.00"))

    def close(self, db):
        return AccountsService(db).close_period(str(self.company), PeriodLockCreate(
            period_start=self.day, period_end=self.day, reason="concurrency test", closed_by="test"))

    def test_period_close_waits_for_inflight_posting(self):
        with self.session(self.company) as db:
            self.open(db, self.pool_a, "opening", "2", "10")
        with self.session(self.company) as holder:
            store.post_issue(holder, self.pool_a, self.source("issue"), self.day, "1")
            closed = self.race(holder, self.close)
        self.assertTrue(closed["is_active"])
        with self.session(self.company) as db:
            balance = store.get_balance(db, self.pool_a)
            self.assertEqual((balance["quantity"], balance["value"]), (Decimal("1.000"), Decimal("5.00")))
            with self.assertRaises(HTTPException):
                store.post_issue(db, self.pool_a, self.source("after-close"), self.day, "1")

    def test_inflight_close_blocks_and_rejects_later_posting(self):
        with self.session(self.company) as db:
            self.open(db, self.pool_a, "opening", "2", "10")
        with self.session(self.company) as holder:
            lock_ledger_period(holder, str(self.company))
            blocker_pid = holder.execute(text("select pg_backend_pid()")).scalar_one()
            ready = Queue()
            with ThreadPoolExecutor(max_workers=1) as executor:
                future = executor.submit(self.worker, self.company, ready, lambda db: store.post_issue(
                    db, self.pool_a, self.source("after-close"), self.day, "1"))
                try:
                    self.wait_blocked(ready.get(timeout=8), blocker_pid)
                finally:
                    self.close(holder)
                result = future.result(timeout=12)
        self.assertIsInstance(result, HTTPException)
        self.assertEqual(result.status_code, 422)
        with self.session(self.company) as db:
            balance = store.get_balance(db, self.pool_a)
            self.assertEqual((balance["quantity"], balance["value"], balance["sequence"]),
                             (Decimal("2.000"), Decimal("10.00"), 1))
