"""Dedicated loopback-only PostgreSQL integration tests; never use an application DB."""
import os
from urllib.parse import urlparse
import unittest
from unittest.mock import patch
from uuid import uuid4
from datetime import date
from decimal import Decimal
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from time import sleep
from pathlib import Path
import importlib.util

import dotenv

API = Path(__file__).resolve().parents[1]
RAW = os.environ.get("SALES_GL_TEST_DATABASE_URL")
if RAW:
    parsed = urlparse(RAW)
    if (RAW != os.environ.get("DATABASE_URL") or parsed.scheme != "postgresql+psycopg"
            or parsed.hostname != "127.0.0.1" or parsed.port != 56683
            or parsed.username != "sales_test" or parsed.path != "/sales_gl_test"
            or not parsed.password or parsed.query):
        raise RuntimeError("Refusing non-isolated sales test database")

    with patch.object(dotenv, "load_dotenv", return_value=False):
        from test_general_ledger_postgres import validated_test_url

        validated_test_url(RAW, [dotenv.dotenv_values(API / ".env").get("DATABASE_URL")])
        from alembic.migration import MigrationContext
        from alembic.operations import Operations
        from sqlalchemy import create_engine, text
        from sqlalchemy.orm import Session
        from sqlalchemy.exc import DBAPIError
        from fastapi import HTTPException
        from app.schemas.billing import InvoiceCreate, InvoiceLineCreate
        from app.schemas.collections import ReceivablePaymentCreate
        from app.schemas.general_ledger import VoucherReversal
        from app.services.billing_service import BillingService
        from app.services.document_cancellation import Cancellation, cancel_document
        from app.services.collections_service import CollectionsService
        from app.services import general_ledger
        from app.services import general_ledger_interface


@unittest.skipUnless(RAW, "Dedicated sales test database not configured")
class SalesPostgresTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if os.environ.get("SALES_GL_TEST_DATABASE_URL") != RAW or os.environ.get("DATABASE_URL") != RAW:
            raise RuntimeError("Sales test database environment changed after import")
        validated_test_url(RAW, [dotenv.dotenv_values(API / ".env").get("DATABASE_URL")])
        cls.schema = "sales_test_" + uuid4().hex
        cls.engine = create_engine(RAW, connect_args={"hostaddr": "127.0.0.1",
            "options": f"-csearch_path={cls.schema},public -cstatement_timeout=10000"})
        with cls.engine.connect() as c:
            identity = c.execute(text("""select current_database() as db, current_user as username,
                host(inet_server_addr()) as host, inet_server_port() as port,
                current_setting('data_directory') as data_directory""")).mappings().one()
            expected = API.parent / ".sales_gl_isolated" / "data"
            if (identity["db"] != "sales_gl_test" or identity["username"] != "sales_test"
                    or identity["host"] != "127.0.0.1" or identity["port"] != 56683
                    or os.path.normcase(os.path.abspath(identity["data_directory"]))
                    != os.path.normcase(os.path.abspath(str(expected)))):
                cls.engine.dispose()
                raise RuntimeError("Refusing database outside the disposable sales cluster")
        with cls.engine.begin() as c:
            c.exec_driver_sql(f'create schema "{cls.schema}"')
            c.exec_driver_sql(f'grant usage on schema "{cls.schema}" to tenali_runtime')
            c.exec_driver_sql("""
                create table companies (id uuid primary key, company_name text, address text, gst_number text,
                  gst_registered boolean, udyam_number text, logo_url text, phone text, email text, website text,
                  invoice_settings jsonb, prices_include_gst boolean);
                create table tenant_users (id uuid primary key, is_active boolean not null default true);
                create table tenant_memberships (company_id uuid,user_id uuid,role text,is_active boolean);
                create table accounting_period_locks (id uuid primary key default gen_random_uuid(),company_id uuid,
                  period_start date,period_end date,is_active boolean);
                create function tenali_current_company() returns uuid language sql stable as $$
                    select nullif(current_setting('app.tenant_id',true),'')::uuid $$;
                create table parties(id uuid primary key,company_id uuid,legal_name text,gst_number text,address text,is_active boolean);
                create table accounts(id uuid primary key,company_id uuid,account_type text,party_id uuid,
                  opening_balance numeric,is_active boolean);
                create table invoices (
                  id uuid primary key default gen_random_uuid(),company_id uuid,store_id uuid,invoice_number text,
                  customer_party_id uuid,customer_gst text,invoice_date date,subtotal numeric,gst_total numeric,total numeric,
                  payment_mode text,account_id uuid,reference text,status text,collection_status text,amount_received numeric,
                  due_date date,reminder_date date,bad_debt_reason text,created_at timestamptz default now(),
                  document_data jsonb,cancelled_at date,cancellation_reason text);
                create table receivables (id uuid primary key default gen_random_uuid(),company_id uuid,party_id uuid,
                  invoice_id uuid,reference text,amount_due numeric,amount_received numeric,status text,due_date date,
                  reminder_date date,notes text,bad_debt_reason text,updated_at timestamptz);
                create table receivable_payments (id uuid primary key default gen_random_uuid(),company_id uuid,receivable_id uuid,amount numeric);
                create table account_transactions (id uuid primary key default gen_random_uuid(),company_id uuid,
                  source_type text,source_id uuid,from_account_id uuid,to_account_id uuid,amount numeric,
                  transaction_date date,reversal_of_transaction_id uuid);
                create table stock_movements (id uuid primary key default gen_random_uuid(),company_id uuid,reference_type text,reference_id uuid);
                create table posting_requests (company_id uuid,operation text,request_key text,payload_hash text,response jsonb,
                  unique(company_id,operation,request_key));
                grant select,insert,update,delete on companies,tenant_users,tenant_memberships,accounting_period_locks,
                  parties,invoices,receivables,receivable_payments,account_transactions,stock_movements,posting_requests to tenali_runtime;
            """)
            for name in ("070_general_ledger.py", "073_cash_gl_mapping.py", "074_sales_gl_service.py"):
                spec = importlib.util.spec_from_file_location(name[:-3], API / "alembic" / "versions" / name)
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                with Operations.context(MigrationContext.configure(c)):
                    module.upgrade()

    @classmethod
    def tearDownClass(cls):
        with cls.engine.begin() as c:
            c.exec_driver_sql(f'drop schema "{cls.schema}" cascade')
        cls.engine.dispose()

    def setUp(self):
        self.company, self.other, self.user, self.party, self.store, self.ar, self.income = [uuid4() for _ in range(7)]
        with self.engine.begin() as c:
            c.execute(text("""insert into companies(id,company_name,address,gst_registered,invoice_settings,prices_include_gst)
                values (:c,'Co','Address',false,'{}',false),(:o,'Other','Address',false,'{}',false)"""),
                {"c": self.company, "o": self.other})
            c.execute(text("insert into tenant_users(id) values(:u)"), {"u": self.user})
            c.execute(text("insert into tenant_memberships values(:c,:u,'owner',true)"), {"c": self.company, "u": self.user})
            c.execute(text("insert into parties values(:p,:c,'Customer',null,'Address',true)"), {"p": self.party, "c": self.company})
            c.execute(text("""insert into gl_accounts(id,company_id,code,name,account_type)
                values(:a,:c,'AR','AR','asset'),(:b,:c,'REV','Revenue','income')"""),
                {"a": self.ar, "b": self.income, "c": self.company})
            c.execute(text("""insert into sales_gl_policies(company_id,receivable_account_id,revenue_account_id,reviewed_by,service_only,zero_tax_only,active)
                values(:c,:a,:b,:u,true,true,true)"""), {"c": self.company, "a": self.ar, "b": self.income, "u": self.user})
        doc = {"lines": [{"product_id": None, "variant_id": None, "taxable": "100.00",
                           "cgst": "0.00", "sgst": "0.00", "igst": "0.00"}],
               "subtotal": "100.00", "gst_total": "0.00", "total": "100.00"}
        store = {"id": self.store, "fulfilment_store_id": None}
        patches = (
            patch.dict(os.environ, {"TENALI_SALES_GL_ENABLED": "true"}),
            patch("app.services.billing_service.get_store", return_value=store),
            patch("app.services.billing_service.stock_store", return_value=store),
            patch("app.services.billing_service.resolve_product_lines"),
            patch("app.services.billing_service.build_invoice_document", return_value=doc),
            patch("app.services.billing_service.book_stock"),
            patch.object(BillingService, "_new_invoice_number", side_effect=lambda *args: str(uuid4())),
        )
        for item in patches:
            item.start()
            self.addCleanup(item.stop)

    def session(self):
        db = Session(self.engine)
        db.info.update(tenant_context={"company_id": str(self.company), "user_id": str(self.user)}, tenali_managed_schema=True)
        db.execute(text("set local role tenali_runtime"))
        db.execute(text("select set_config('app.tenant_id',:c,true)"), {"c": str(self.company)})
        return db

    def payload(self, key="test-key-0001", **changes):
        data = dict(customer_party_id=self.party, invoice_date=date(2026, 1, 1),
                    idempotency_key=key, sales_gl_service_attestation=True,
                    lines=[InvoiceLineCreate(description="Consulting",quantity=Decimal("1"),rate=Decimal("100"))])
        data.update(changes)
        return InvoiceCreate(**data)

    def create(self, payload):
        with self.session() as db:
            result = BillingService(db).create_invoice(str(self.company), payload)
            return result

    def test_post_retry_and_concurrent_retry(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self.create(self.payload()), range(2)))
        self.assertEqual(str(results[0]["id"]), str(results[1]["id"]))
        with self.engine.connect() as c:
            self.assertEqual(c.execute(text("select count(*) from gl_vouchers where company_id=:c"),
                                       {"c": self.company}).scalar_one(), 1)

    def test_manual_report_excludes_sales_voucher(self):
        self.create(self.payload())
        with self.session() as db:
            report = general_ledger_interface.trial_balance(db, str(self.company), date(2026, 1, 31))
        self.assertEqual(report["debit_total"], Decimal("0"))
        self.assertEqual(report["scope"]["excluded_posted_voucher_count"], 1)
        self.assertIn("sales_invoice", report["scope"]["excluded_posted_source_types"])

    def test_cancellation_and_guards_with_global_flag_off(self):
        invoice = self.create(self.payload())
        with self.session() as db, patch.dict(os.environ, {"TENALI_SALES_GL_ENABLED": "false"}):
            with self.assertRaises(DBAPIError):
                db.execute(text("insert into account_transactions(company_id,source_type,source_id) values(:c,'invoice',:i)"),
                           {"c": self.company, "i": invoice["id"]})
            db.rollback()
        with self.session() as db, patch.dict(os.environ, {"TENALI_SALES_GL_ENABLED": "false"}), \
             patch("app.services.document_cancellation.lock_invoice_receivables", return_value=({}, None)), \
             patch("app.services.document_cancellation.receipt_totals", return_value=(Decimal("0"), Decimal("0"))), \
             patch("app.services.document_cancellation.booked_store", return_value=str(self.store)), \
             patch("app.services.document_cancellation.book_stock"):
            result = cancel_document(db, str(self.company), "invoice", str(invoice["id"]),
                                     Cancellation(reason="Cancelled", cancellation_date=date(2026, 1, 2)))
            self.assertEqual(result["status"], "CANCELLED")
        with self.engine.connect() as c:
            self.assertEqual(c.execute(text("select count(*) from gl_vouchers where company_id=:c and reversal_of is not null"),
                                       {"c": self.company}).scalar_one(), 1)
        with self.session() as db, self.assertRaises(HTTPException) as error:
            cancel_document(db, str(self.company), "invoice", str(invoice["id"]),
                            Cancellation(reason="Different", cancellation_date=date(2026, 1, 2)))
        self.assertEqual(error.exception.status_code, 409)

    def test_unsupported_sales_fail_without_posting(self):
        for changes in ({"sales_gl_service_attestation": None}, {"amount_received": Decimal("1")},
                        {"lines": [InvoiceLineCreate(description="Goods", quantity=1, rate=100, product_id=uuid4())]}):
            with self.subTest(changes=changes), self.assertRaises(HTTPException):
                self.create(self.payload(**changes))
        with self.engine.connect() as c:
            self.assertEqual(c.execute(text("select count(*) from invoices where company_id=:c"), {"c": self.company}).scalar_one(), 0)
            self.assertEqual(c.execute(text("select count(*) from gl_vouchers where company_id=:c"), {"c": self.company}).scalar_one(), 0)

    def test_active_tenant_cannot_silently_post_when_global_flag_disabled(self):
        omitted = InvoiceCreate.model_validate(self.payload().model_dump(exclude={"sales_gl_service_attestation"}))
        with patch.dict(os.environ, {"TENALI_SALES_GL_ENABLED": "false"}):
            with self.assertRaises(HTTPException) as error:
                self.create(self.payload())
            self.assertEqual(error.exception.status_code, 422)
            with self.assertRaises(HTTPException) as error:
                self.create(omitted)
            self.assertEqual(error.exception.status_code, 503)
        with self.engine.connect() as c:
            self.assertEqual(c.execute(text("select count(*) from invoices where company_id=:c"), {"c": self.company}).scalar_one(), 0)

    def test_attestation_without_active_tenant_policy_is_rejected(self):
        with self.session() as db:
            db.info["tenant_context"]["company_id"] = str(self.other)
            db.execute(text("select set_config('app.tenant_id',:company,true)"), {"company": str(self.other)})
            with self.assertRaises(HTTPException) as error:
                BillingService(db).create_invoice(str(self.other), self.payload())
            self.assertEqual(error.exception.status_code, 422)
            self.assertEqual(db.execute(text("select count(*) from invoices where company_id=:company"),
                                        {"company": self.other}).scalar_one(), 0)

    def test_enabled_sales_without_migration_fails_closed(self):
        from app.services.sales_gl import policy_for_invoice
        with self.session() as db:
            db.execute(text("set local search_path=pg_catalog"))
            with self.assertRaises(HTTPException) as error:
                policy_for_invoice(db, self.company)
            self.assertEqual(error.exception.status_code, 503)

    def test_taxed_invoice_is_rejected(self):
        document = {"lines": [{"product_id": None, "variant_id": None, "taxable": "100.00",
                               "cgst": "9.00", "sgst": "9.00", "igst": "0.00"}],
                    "subtotal": "100.00", "gst_total": "18.00", "total": "118.00"}
        with patch("app.services.billing_service.build_invoice_document", return_value=document), self.assertRaises(HTTPException) as error:
            self.create(self.payload())
        self.assertIn("Taxed sales", error.exception.detail)
        with self.engine.connect() as c:
            self.assertEqual(c.execute(text("select count(*) from gl_vouchers where company_id=:c"), {"c": self.company}).scalar_one(), 0)

    def test_source_guards_block_collections_stock_deletion_and_mutation(self):
        invoice = self.create(self.payload())
        with self.engine.connect() as c:
            receivable = c.execute(text("select id from receivables where invoice_id=:i"), {"i": invoice["id"]}).scalar_one()
        statements = [
            ("insert into receivable_payments(company_id,receivable_id,amount) values(:c,:r,1)", {"c": self.company, "r": receivable}),
            ("insert into stock_movements(company_id,reference_type,reference_id) values(:c,'invoice',:i)", {"c": self.company, "i": invoice["id"]}),
            ("delete from invoices where company_id=:c and id=:i", {"c": self.company, "i": invoice["id"]}),
            ("update invoices set total=99 where company_id=:c and id=:i", {"c": self.company, "i": invoice["id"]}),
            ("update receivables set status='BAD_DEBT' where company_id=:c and id=:r", {"c": self.company, "r": receivable}),
            ("update receivables set status='SETTLED' where company_id=:c and id=:r", {"c": self.company, "r": receivable}),
        ]
        with patch.dict(os.environ, {"TENALI_SALES_GL_ENABLED": "false"}):
            for sql, params in statements:
                with self.subTest(sql=sql), self.session() as db:
                    with self.assertRaises(DBAPIError):
                        db.execute(text(sql), params)
                    db.rollback()

    def test_collection_service_returns_visible_rejection_after_flag_disabled(self):
        invoice = self.create(self.payload())
        with self.engine.connect() as c:
            receivable = c.execute(text("select id from receivables where invoice_id=:i"), {"i": invoice["id"]}).scalar_one()
        with self.session() as db, patch.dict(os.environ, {"TENALI_SALES_GL_ENABLED": "false"}), \
             self.assertRaises(HTTPException) as error:
            CollectionsService(db).collect_receivable(str(receivable), str(self.company),
                ReceivablePaymentCreate(amount=Decimal("1"), account_id=uuid4(), payment_mode="bank",
                                        idempotency_key="receipt-0001"))
        self.assertEqual(error.exception.status_code, 422)
        self.assertIn("not supported", error.exception.detail)

    def test_closed_period_rolls_back_posting_and_cancellation(self):
        with self.engine.begin() as c:
            c.execute(text("insert into accounting_period_locks(company_id,period_start,period_end,is_active) values(:c,'2026-01-01','2026-01-01',true)"), {"c": self.company})
        with self.assertRaises(HTTPException):
            self.create(self.payload())
        with self.engine.begin() as c:
            c.execute(text("update accounting_period_locks set is_active=false where company_id=:c"), {"c": self.company})
        invoice = self.create(self.payload())
        with self.engine.begin() as c:
            c.execute(text("insert into accounting_period_locks(company_id,period_start,period_end,is_active) values(:c,'2026-01-02','2026-01-02',true)"), {"c": self.company})
        with self.session() as db, patch("app.services.document_cancellation.lock_invoice_receivables", return_value=({}, None)), \
             patch("app.services.document_cancellation.receipt_totals", return_value=(Decimal("0"), Decimal("0"))), \
             self.assertRaises(HTTPException):
            cancel_document(db, str(self.company), "invoice", str(invoice["id"]),
                            Cancellation(reason="Cancelled", cancellation_date=date(2026, 1, 2)))
        with self.engine.connect() as c:
            self.assertEqual(c.execute(text("select status from invoices where id=:i"), {"i": invoice["id"]}).scalar_one(), "POSTED")
            self.assertEqual(c.execute(text("select count(*) from gl_vouchers where company_id=:c and reversal_of is not null"),
                                       {"c": self.company}).scalar_one(), 0)

    def test_tenant_scope_and_conflicting_replay(self):
        self.create(self.payload())
        with self.assertRaises(HTTPException) as error:
            self.create(self.payload(sales_gl_service_attestation=False))
        self.assertEqual(error.exception.status_code, 409)
        from app.services.sales_gl import policy_for_invoice
        with self.session() as db, self.assertRaises(HTTPException) as error:
            policy_for_invoice(db, self.other)
        self.assertEqual(error.exception.status_code, 403)

    def test_concurrent_cancellation_creates_one_reversal(self):
        invoice = self.create(self.payload())
        def cancel(_):
            with self.session() as db:
                return cancel_document(db, str(self.company), "invoice", str(invoice["id"]),
                                       Cancellation(reason="Cancelled", cancellation_date=date(2026, 1, 2)))
        with patch("app.services.document_cancellation.lock_invoice_receivables", return_value=({}, None)), \
             patch("app.services.document_cancellation.receipt_totals", return_value=(Decimal("0"), Decimal("0"))), \
             patch("app.services.document_cancellation.booked_store", return_value=str(self.store)), \
             patch("app.services.document_cancellation.book_stock"), ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(cancel, range(2)))
        self.assertTrue(all(result["status"] == "CANCELLED" for result in results))
        with self.engine.connect() as c:
            self.assertEqual(c.execute(text("select count(*) from gl_vouchers where company_id=:c and reversal_of is not null"),
                                       {"c": self.company}).scalar_one(), 1)

    def test_concurrent_period_close_blocks_cancellation(self):
        invoice = self.create(self.payload())
        started = Event()
        def cancel():
            with self.session() as db:
                started.set()
                return cancel_document(db, str(self.company), "invoice", str(invoice["id"]),
                                       Cancellation(reason="Cancelled", cancellation_date=date(2026, 1, 2)))
        with patch("app.services.document_cancellation.lock_invoice_receivables", return_value=({}, None)), \
             patch("app.services.document_cancellation.receipt_totals", return_value=(Decimal("0"), Decimal("0"))), \
             ThreadPoolExecutor(max_workers=1) as pool, self.engine.connect() as c:
            transaction = c.begin()
            c.execute(text("select pg_advisory_xact_lock(hashtextextended(:key,0))"),
                      {"key": f"gl-period:{self.company}"})
            future = pool.submit(cancel)
            self.assertTrue(started.wait(5))
            sleep(0.1)
            c.execute(text("insert into accounting_period_locks(company_id,period_start,period_end,is_active) values(:c,'2026-01-02','2026-01-02',true)"),
                      {"c": self.company})
            transaction.commit()
            with self.assertRaises(HTTPException):
                future.result(timeout=10)
        with self.engine.connect() as c:
            self.assertEqual(c.execute(text("select status from invoices where id=:i"), {"i": invoice["id"]}).scalar_one(), "POSTED")

    def test_failure_after_posting_rolls_back_invoice_and_voucher(self):
        with patch("app.services.billing_service.finish_posting", side_effect=RuntimeError("test rollback")), \
             self.assertRaises(RuntimeError):
            self.create(self.payload())
        with self.engine.connect() as c:
            self.assertEqual(c.execute(text("select count(*) from invoices where company_id=:c"), {"c": self.company}).scalar_one(), 0)
            self.assertEqual(c.execute(text("select count(*) from gl_vouchers where company_id=:c"), {"c": self.company}).scalar_one(), 0)

    def test_preexisting_stock_movement_prevents_invoice_link_commit(self):
        from app.services import sales_gl
        original = sales_gl.post_invoice
        def inject(db, company, row, document, policy):
            db.execute(text("insert into stock_movements(company_id,reference_type,reference_id) values(:c,'invoice',:i)"),
                       {"c": company, "i": row["id"]})
            return original(db, company, row, document, policy)
        with patch.object(sales_gl, "post_invoice", side_effect=inject), self.assertRaises(DBAPIError):
            self.create(self.payload())
        with self.engine.connect() as c:
            self.assertEqual(c.execute(text("select count(*) from invoices where company_id=:c"), {"c": self.company}).scalar_one(), 0)

    def test_sales_voucher_cannot_be_reversed_as_manual(self):
        invoice = self.create(self.payload())
        with self.session() as db:
            voucher = db.execute(text("select sales_gl_voucher_id from invoices where id=:i"), {"i": invoice["id"]}).scalar_one()
            general_ledger.reverse_voucher(db, self.company, voucher, VoucherReversal(
                voucher_date=date(2026, 1, 2), description="Wrong reversal", source_type="manual", source_id="wrong"))
            with self.assertRaises(DBAPIError):
                db.commit()
            db.rollback()

    def test_policy_requires_tenant_owner_review(self):
        with self.engine.begin() as c:
            c.execute(text("insert into gl_accounts(id,company_id,code,name,account_type) values(:a,:c,'AR','AR','asset'),(:b,:c,'REV','Revenue','income')"),
                      {"a": uuid4(), "b": uuid4(), "c": self.other})
        with self.assertRaises(DBAPIError):
            with self.engine.begin() as c:
                c.execute(text("""insert into sales_gl_policies(company_id,receivable_account_id,revenue_account_id,reviewed_by,service_only,zero_tax_only,active)
                    select :c,(select id from gl_accounts where company_id=:c and code='AR'),
                           (select id from gl_accounts where company_id=:c and code='REV'),:u,true,true,true"""),
                    {"c": self.other, "u": self.user})

    def test_policy_row_security_blocks_other_tenants(self):
        other_user, ar, revenue = uuid4(), uuid4(), uuid4()
        with self.engine.begin() as c:
            c.execute(text("insert into tenant_users(id) values(:u)"), {"u": other_user})
            c.execute(text("insert into tenant_memberships values(:c,:u,'owner',true)"), {"c": self.other, "u": other_user})
            c.execute(text("insert into gl_accounts(id,company_id,code,name,account_type) values(:a,:c,'AR','AR','asset'),(:b,:c,'REV','Revenue','income')"),
                      {"a": ar, "b": revenue, "c": self.other})
            c.execute(text("""insert into sales_gl_policies(company_id,receivable_account_id,revenue_account_id,reviewed_by,service_only,zero_tax_only,active)
                values(:c,:a,:b,:u,true,true,true)"""), {"c": self.other, "a": ar, "b": revenue, "u": other_user})
        with self.session() as db:
            count = db.execute(text("select count(*) from sales_gl_policies where company_id=:c"),
                               {"c": self.other}).scalar_one()
            self.assertEqual(count, 0)
