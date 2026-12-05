"""Optional dedicated loopback PostgreSQL test; all DDL and data are rolled back."""
from datetime import date
import importlib.util
import io
import os
from pathlib import Path
import unittest
from unittest.mock import patch
from uuid import uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
from dotenv import dotenv_values
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from test_general_ledger_postgres import validated_test_url
from app.services import inventory_valuation as math
from app.services import inventory_valuation_store as store

API_DIR = Path(__file__).resolve().parents[1]
TEST_URL_ENV = "TENALI_INVENTORY_TEST_DATABASE_URL"


class ValuationDatabaseSafetyTests(unittest.TestCase):
    def test_no_dedicated_url_means_no_engine(self):
        with patch.dict(os.environ, {}, clear=True), patch(__name__ + ".create_engine") as engine:
            with self.assertRaises(unittest.SkipTest):
                ValuationPostgresTests.setUpClass()
            engine.assert_not_called()

    def test_rejects_non_loopback_and_configured_database_name(self):
        for raw, app_urls in (
            ("postgresql+psycopg://user@remote:5432/inventory_test", []),
            ("postgresql+psycopg://user@127.0.0.1:5432/inventory_test?hostaddr=10.0.0.1", []),
            ("postgresql+psycopg://user@127.0.0.1:5432/production", []),
            ("postgresql+psycopg://user@127.0.0.1:5432/inventory_test",
             ["postgresql://app@localhost:5432/inventory_test"]),
        ):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                validated_test_url(raw, app_urls)

    def test_migration_renders_offline_without_an_engine(self):
        spec = importlib.util.spec_from_file_location(
            "inventory_valuation_offline_test", API_DIR / "alembic" / "versions" / "071_inventory_valuation.py")
        migration = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(migration)
        output = io.StringIO()
        context = MigrationContext.configure(dialect_name="postgresql", opts={"as_sql": True, "output_buffer": output})
        with patch(__name__ + ".create_engine") as engine, Operations.context(context):
            migration.upgrade()
            engine.assert_not_called()
        self.assertIn("create constraint trigger inventory_valuation_request_complete", output.getvalue())


class ValuationPostgresTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        raw = os.environ.get(TEST_URL_ENV)
        if not raw:
            raise unittest.SkipTest(f"{TEST_URL_ENV} is not set")
        app_env = dotenv_values(API_DIR / ".env")
        url, hostaddr = validated_test_url(raw, [os.environ.get("DATABASE_URL"), app_env.get("DATABASE_URL")])
        cls.engine = create_engine(url, connect_args={
            "hostaddr": hostaddr, "options": "-cstatement_timeout=10000",
        })

    @classmethod
    def tearDownClass(cls):
        cls.engine.dispose()

    def setUp(self):
        self.conn = self.engine.connect()
        self.transaction = self.conn.begin()
        self.addCleanup(self.conn.close)
        self.addCleanup(self.transaction.rollback)
        safe_role = self.conn.execute(text("""select not rolsuper and not rolbypassrls
            from pg_roles where rolname='tenali_runtime'""")).scalar_one_or_none()
        member = self.conn.execute(text("""select current_user <> 'tenali_runtime'
            and pg_has_role(current_user,'tenali_runtime','MEMBER')""")).scalar_one()
        if not safe_role or not member:
            self.skipTest("Dedicated test user needs membership in non-superuser tenali_runtime")
        schema = "tenali_valuation_test_" + uuid4().hex
        self.conn.exec_driver_sql(f'create schema "{schema}"')
        self.conn.exec_driver_sql(f'grant usage on schema "{schema}" to tenali_runtime')
        self.conn.exec_driver_sql(f'set local search_path to "{schema}",public')
        self.conn.exec_driver_sql("""
            create table companies(id uuid primary key);
            create table tenant_users(id uuid primary key);
            create table products(id uuid primary key, company_id uuid not null,
                                  unique(company_id,id));
            create table product_variants(id uuid primary key, product_id uuid not null references products(id));
            create table stores(id uuid primary key, company_id uuid not null, holds_stock boolean not null,
                                unique(company_id,id));
            create table accounting_period_locks(company_id uuid not null, period_start date not null,
                                                 period_end date not null, is_active boolean not null);
            create function tenali_current_company() returns uuid language sql stable as $$
                select nullif(current_setting('app.tenant_id',true),'')::uuid
            $$;
            grant select on products,product_variants,stores,accounting_period_locks to tenali_runtime;
        """)
        spec = importlib.util.spec_from_file_location(
            "inventory_valuation_migration_test", API_DIR / "alembic" / "versions" / "071_inventory_valuation.py")
        migration = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(migration)
        with Operations.context(MigrationContext.configure(self.conn)):
            migration.upgrade()
        self.company, self.other, self.product, self.store, self.target = (uuid4() for _ in range(5))
        self.conn.execute(text("insert into companies values(:a),(:b)"), {"a": self.company, "b": self.other})
        self.conn.execute(text("insert into products values(:id,:company)"), {"id": self.product, "company": self.company})
        self.conn.execute(text("insert into stores values(:a,:company,true),(:b,:company,true)"),
                          {"a": self.store, "b": self.target, "company": self.company})
        self.conn.execute(text("""insert into accounting_period_locks values
            (:company, '2025-01-01', '2025-12-31', true)"""), {"company": self.company})
        self.conn.exec_driver_sql("set local role tenali_runtime")
        self.conn.execute(text("select set_config('app.tenant_id',:company,true)"), {"company": str(self.company)})
        self.db = Session(bind=self.conn, join_transaction_mode="create_savepoint")
        self.addCleanup(self.db.close)
        self.db.info["tenant_context"] = {"company_id": str(self.company), "role": "owner"}
        self.pool = math.Pool(self.company, self.store, self.product)
        self.target_pool = math.Pool(self.company, self.target, self.product)
        self.day = date(2026, 1, 1)

    def source(self, name):
        return store.Source("test", name, "1")

    def test_writer_constraints_rls_and_immutable_evidence(self):
        store.post_opening(self.db, self.pool, self.source("a"), self.day, "3", "10")
        store.post_opening(self.db, self.target_pool, self.source("b"), self.day, "0", "0")
        issue = store.post_issue(self.db, self.pool, self.source("issue"), self.day, "1")
        self.assertEqual(str(issue["events"][0]["value"]), "3.33")
        self.assertTrue(store.post_issue(self.db, self.pool, self.source("issue"), self.day, "1")["replayed"])
        transfer = store.post_transfer(self.db, self.pool, self.target_pool, self.source("transfer"), self.day, "1")
        self.assertEqual(len(transfer["events"]), 2)
        store.reverse_request(self.db, self.company, transfer["id"], self.source("undo"), self.day)
        self.db.execute(text("set constraints all immediate"))
        with self.assertRaises(DBAPIError):
            with self.db.begin_nested():
                self.db.execute(text("update inventory_valuation_events set value=0"))
        self.db.execute(text("select set_config('app.tenant_id',:company,true)"), {"company": str(self.other)})
        self.assertEqual(self.db.execute(text("select count(*) from inventory_valuation_events")).scalar_one(), 0)

    def test_period_backdating_and_deferred_completeness(self):
        from fastapi import HTTPException

        with self.assertRaises(HTTPException):
            store.post_opening(self.db, self.pool, self.source("closed"), date(2025, 1, 1), "1", "2")
        store.post_opening(self.db, self.pool, self.source("opening"), date(2026, 1, 2), "1", "2")
        with self.assertRaises(HTTPException):
            store.post_issue(self.db, self.pool, self.source("backdated"), self.day, "1")
        with self.assertRaises(DBAPIError):
            with self.db.begin_nested():
                self.db.execute(text("""insert into inventory_valuation_requests
                    (id,company_id,source_type,source_id,source_line,operation,payload_hash,event_count)
                    values(:id,:company,'test','incomplete','1','ISSUE',:hash,1)"""),
                    {"id": uuid4(), "company": self.company, "hash": "a" * 64})
                self.db.execute(text("set constraints all immediate"))
