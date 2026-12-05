"""Test-only policy approval on a runner-owned disposable PostgreSQL cluster."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date
import os
from threading import Event
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

import test_089_reviewer_proof_gate_owned_postgres as support
import test_borrowing_gl_review_postgres as fixture


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the owned PostgreSQL runner")
class TestServicePolicyApproval(unittest.TestCase):
    revision_target = "090_test_service_policy_approval"
    setUpClass = classmethod(support.ReviewerGateTests.setUpClass.__func__)
    tearDownClass = classmethod(support.ReviewerGateTests.tearDownClass.__func__)
    connection = support.ReviewerGateTests.connection
    insert_session = support.ReviewerGateTests.insert_session
    bind = support.ReviewerGateTests.bind
    proof = support.ReviewerGateTests.proof
    set_proof = support.ReviewerGateTests.set_proof
    session = fixture.BorrowingGLReviewPostgresTests.session

    def setUp(self):
        fixture.BorrowingGLReviewPostgresTests.setUp(self)
        self.income, self.expense = uuid4(), uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into gl_accounts(id,company_id,code,name,account_type)
                values(:income,:company,'REV','Revenue','income'),
                      (:expense,:company,'EXP','Expense','expense')"""),
                {"income": self.income, "expense": self.expense, "company": self.company})

    def allow(self):
        with self.engine.begin() as conn:
            conn.execute(text("""insert into service_gl_policy_test_allowlist(company_id,reason)
                values(:company,'Disposable tenant')"""), {"company": self.company})

    def activate(self, conn, kind, **overrides):
        values = {"company": self.company, "reviewer": self.owner,
                  "first": self.asset if kind == "sales" else self.liability,
                  "second": self.income if kind == "sales" else self.expense,
                  "confirmation": "ENABLE TEST SERVICE ONLY"}
        values.update(overrides)
        conn.execute(text(f"""select public.test_activate_{kind}_service_policy(
            :company,:reviewer,:first,:second,:confirmation)"""), values)

    def assert_rejected(self, conn, kind, sqlstate, **overrides):
        with self.assertRaises(DBAPIError) as error, conn.begin_nested():
            self.activate(conn, kind, **overrides)
        self.assertEqual(error.exception.orig.sqlstate, sqlstate)

    def test_owner_can_activate_both_policies_with_proof_and_allowlist(self):
        cookie, _ = self.insert_session()
        self.allow()
        with self.connection() as conn:
            self.bind(conn)
            self.set_proof(conn, self.proof(conn, cookie))
            self.activate(conn, "sales")
            self.activate(conn, "purchase")
            self.assertEqual(conn.execute(text("""select reviewed_by,service_only,zero_tax_only,active
                from sales_gl_policies where company_id=:company"""),
                {"company": self.company}).one(), (self.owner, True, True, True))
            self.assertEqual(conn.execute(text("""select reviewed_by,active from purchase_gl_policies
                where company_id=:company"""), {"company": self.company}).one(), (self.owner, True))
            with self.assertRaises(DBAPIError) as error, conn.begin_nested():
                conn.execute(text("""insert into purchase_gl_policies
                    (company_id,payable_account_id,expense_account_id,reviewed_by,active)
                    values(:c,:p,:e,:u,true)"""),
                    {"c": self.other, "p": self.liability, "e": self.expense, "u": self.owner})
            self.assertEqual(error.exception.orig.sqlstate, "42501")
        with self.connection() as conn:
            self.bind(conn, actor=self.staff)
            self.assert_rejected(conn, "sales", "42501")

    def test_forgery_wrong_actor_missing_confirmation_and_allowlist_fail(self):
        cookie, digest = self.insert_session()
        staff_cookie, _ = self.insert_session(actor=self.staff)
        with self.connection() as conn:
            self.bind(conn)
            with self.assertRaises(DBAPIError) as forbidden, conn.begin_nested():
                conn.execute(text("""insert into service_gl_policy_test_allowlist(company_id,reason)
                    values(:company,'Self allowlist')"""), {"company": self.company})
            self.assertEqual(forbidden.exception.orig.sqlstate, "42501")
            for kind in ("sales", "purchase"):
                self.assert_rejected(conn, kind, "42501")
            self.set_proof(conn, "0" * 64)
            self.assert_rejected(conn, "sales", "42501")
            self.set_proof(conn, self.proof(conn, staff_cookie, actor=self.staff))
            self.bind(conn, actor=self.staff)
            self.assert_rejected(conn, "sales", "42501", reviewer=self.staff)
            self.bind(conn)
            self.set_proof(conn, self.proof(conn, cookie))
            self.assert_rejected(conn, "sales", "42501", company=self.other)
            self.assert_rejected(conn, "sales", "42501")
        self.allow()
        with self.connection() as conn:
            self.bind(conn)
            self.set_proof(conn, self.proof(conn, cookie))
            for kind in ("sales", "purchase"):
                self.assert_rejected(conn, kind, "23514", confirmation="yes")
                self.assert_rejected(conn, kind, "42501", reviewer=self.staff)
        with self.connection() as conn:
            self.bind(conn, actor=self.staff)
            self.assert_rejected(conn, "sales", "42501")

    def test_history_and_wrong_account_type_are_rejected(self):
        from app.schemas.general_ledger import LedgerLine, VoucherCreate
        from app.services import general_ledger

        cookie, _ = self.insert_session()
        self.allow()
        with self.session() as db:
            general_ledger.post_voucher(db, self.company, VoucherCreate(
                voucher_date=date(2026, 1, 1), description="Existing opening",
                source_type="test", source_id=str(uuid4()),
                lines=[LedgerLine(account_id=self.asset, debit="1"),
                       LedgerLine(account_id=self.liability, credit="1")]))
            db.execute(text("""insert into purchases(company_id,vendor_party_id,purchase_date,
                subtotal,total,receipt_type,line_items,bill_number)
                values(:company,:party,current_date,10,10,'SERVICE','[]','HISTORY-1')"""),
                {"company": self.company, "party": self.party})
        with self.connection() as conn:
            self.bind(conn)
            self.set_proof(conn, self.proof(conn, cookie))
            self.assert_rejected(conn, "sales", "23514")
            self.assert_rejected(conn, "purchase", "23514")
            other_asset = uuid4()
            with self.engine.begin() as authority:
                authority.execute(text("""insert into gl_accounts(id,company_id,code,name,account_type)
                    values(:id,:company,'OTHER','Other asset','asset')"""),
                    {"id": other_asset, "company": self.company})
            with self.assertRaises(DBAPIError), conn.begin_nested():
                self.activate(conn, "sales", first=other_asset, second=self.expense)

    def exercise_inflight_document(self, kind):
        cookie, _ = self.insert_session()
        self.allow()
        started = Event()

        def activate():
            with self.connection() as conn:
                self.bind(conn)
                self.set_proof(conn, self.proof(conn, cookie))
                started.set()
                try:
                    self.activate(conn, kind)
                except DBAPIError as error:
                    return error.orig.sqlstate
                return "activated"

        with self.scoped.connect() as blocker, ThreadPoolExecutor(max_workers=1) as pool:
            transaction = blocker.begin()
            try:
                blocker.execute(text("set local role tenali_runtime"))
                self.bind(blocker)
                statement = ("""insert into purchases(company_id,vendor_party_id,purchase_date,
                    subtotal,total,receipt_type,line_items,bill_number)
                    values(:company,:party,current_date,10,10,'SERVICE','[]','INFLIGHT-1')"""
                    if kind == "purchase" else """insert into invoices(company_id,customer_party_id,
                    invoice_number,invoice_date,subtotal,total) values(:company,:party,'TEST',current_date,10,10)""")
                blocker.execute(text(statement),
                    {"company": self.company, "party": self.party})
                pending = pool.submit(activate)
                self.assertTrue(started.wait(5))
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    with self.engine.connect() as observer:
                        waiting = observer.execute(text("""select exists(select 1 from pg_stat_activity
                            where pid<>pg_backend_pid() and wait_event_type='Lock'
                            and query like :query)"""),
                            {"query": f"%test_activate_{kind}_service_policy%"}).scalar_one()
                    if waiting:
                        break
                    time.sleep(0.05)
                self.assertTrue(waiting, "Activation did not wait for the in-flight document")
                transaction.commit()
                self.assertEqual(pending.result(timeout=10), "23514")
            finally:
                if transaction.is_active:
                    transaction.rollback()
        with self.engine.connect() as conn:
            self.assertFalse(conn.execute(text(f"""select exists(select 1 from {kind}_gl_policies
                where company_id=:company)"""), {"company": self.company}).scalar_one())

    def test_inflight_legacy_purchase_is_seen_before_policy_activation(self):
        self.exercise_inflight_document("purchase")

    def test_inflight_legacy_invoice_is_seen_before_policy_activation(self):
        self.exercise_inflight_document("sales")

    def test_existing_document_retry_history_prevents_activation(self):
        cookie, _ = self.insert_session()
        self.allow()
        with self.engine.begin() as conn:
            for operation in ("invoice", "purchase"):
                conn.execute(text("""insert into posting_requests
                    (company_id,operation,request_key,payload_hash,response)
                    values(:company,:operation,:key,'legacy',cast('{}' as jsonb))"""),
                    {"company": self.company, "operation": operation, "key": str(uuid4())})
        with self.connection() as conn:
            self.bind(conn)
            self.set_proof(conn, self.proof(conn, cookie))
            for kind in ("sales", "purchase"):
                self.assert_rejected(conn, kind, "23514")

    def exercise_inflight_retry_history(self, kind, operation):
        cookie, _ = self.insert_session()
        self.allow()
        started = Event()

        def activate():
            with self.connection() as conn:
                self.bind(conn)
                self.set_proof(conn, self.proof(conn, cookie))
                started.set()
                try:
                    self.activate(conn, kind)
                except DBAPIError as error:
                    return error.orig.sqlstate
                return "activated"

        with self.connection() as blocker, ThreadPoolExecutor(max_workers=1) as pool:
            self.bind(blocker)
            blocker.execute(text("""insert into posting_requests
                (company_id,operation,request_key,payload_hash,response)
                values(:company,:operation,:key,'legacy',cast('{}' as jsonb))"""),
                {"company": self.company, "operation": operation, "key": str(uuid4())})
            try:
                pending = pool.submit(activate)
                self.assertTrue(started.wait(5))
                deadline = time.monotonic() + 5
                waiting = False
                while time.monotonic() < deadline:
                    with self.engine.connect() as observer:
                        waiting = observer.execute(text("""select exists(select 1 from pg_stat_activity
                            where pid<>pg_backend_pid() and wait_event_type='Lock'
                            and query like :query)"""),
                            {"query": f"%test_activate_{kind}_service_policy%"}).scalar_one()
                    if waiting:
                        break
                    time.sleep(0.05)
                self.assertTrue(waiting, "Activation did not wait for in-flight retry history")
                blocker.commit()
                self.assertEqual(pending.result(timeout=10), "23514")
            finally:
                if blocker.in_transaction():
                    blocker.rollback()

    def test_inflight_invoice_retry_history_prevents_activation(self):
        self.exercise_inflight_retry_history("sales", "invoice")

    def test_inflight_purchase_retry_history_prevents_activation(self):
        self.exercise_inflight_retry_history("purchase", "purchase")

    def exercise_business_flows(self, gst_registered):
        from fastapi import FastAPI, Request
        from fastapi.testclient import TestClient
        from app.api.routes.general_ledger import router
        from app.core import database
        from app.schemas.billing import InvoiceCreate
        from app.schemas.purchases import PurchaseCreate
        from app.services.billing_service import BillingService
        from app.services.purchases_service import PurchasesService

        cookie, _ = self.insert_session()
        self.allow()
        with self.engine.begin() as conn:
            conn.execute(text("""update companies set gst_registered=:registered,
                gst_number=:gst,address='Synthetic seller' where id=:company"""),
                {"registered": gst_registered, "gst": "33ABCDE1234F1Z5" if gst_registered else None,
                 "company": self.company})
            conn.execute(text("""insert into hsn_masters(company_id,code,description,gst_rate)
                values(:company,'9983','Zero-tax service',0)"""), {"company": self.company})
        identity = {"company_id": str(self.company), "user_id": str(self.owner), "role": "owner"}
        request = SimpleNamespace(
            state=SimpleNamespace(tenant=identity),
            cookies={"tenali_session": cookie},
        )
        app = FastAPI()

        @app.middleware("http")
        async def tenant_context(request: Request, call_next):
            request.state.tenant = identity
            return await call_next(request)

        app.include_router(router, prefix="/general-ledger")
        flags = {"TENALI_GENERAL_LEDGER_ENABLED": "true", "TENALI_SALES_GL_ENABLED": "true",
                 "TENALI_PURCHASE_GL_ENABLED": "true", "TENALI_PURCHASE_GST_REVIEW_ENABLED": "",
                 "TENALI_SERVICE_GL_POLICY_TEST_ENABLED": "true",
                 "TENALI_SERVICE_GL_POLICY_TEST_COMPANY_IDS": str(self.company)}
        with patch.dict(os.environ, flags):
            sales_payload = {"receivable_account_id": str(self.asset),
                             "revenue_account_id": str(self.income),
                             "confirmation": "ENABLE TEST SERVICE ONLY"}
            purchase_payload = {"payable_account_id": str(self.liability),
                                "expense_account_id": str(self.expense),
                                "confirmation": "ENABLE TEST SERVICE ONLY"}
            with TestClient(app, cookies={"tenali_session": cookie}) as client:
                sales_path = "/general-ledger/test-service-policy/sales"
                purchase_path = "/general-ledger/test-service-policy/purchase"
                with patch.dict(os.environ, {"TENALI_SERVICE_GL_POLICY_TEST_ENABLED": ""}):
                    self.assertEqual(client.post(sales_path, json=sales_payload).status_code, 404)
                with patch.dict(os.environ, {"TENALI_SALES_GL_ENABLED": " true "}):
                    self.assertEqual(client.post(sales_path, json=sales_payload).status_code, 503)
                with patch.dict(os.environ, {"TENALI_PURCHASE_GL_ENABLED": "TRUE"}):
                    self.assertEqual(client.post(purchase_path, json=purchase_payload).status_code, 503)
                with patch.dict(os.environ, {"TENALI_SERVICE_GL_POLICY_TEST_COMPANY_IDS": ""}):
                    self.assertEqual(client.post(sales_path, json=sales_payload).status_code, 403)
                identity["role"] = "staff"
                self.assertEqual(client.post(sales_path, json=sales_payload).status_code, 403)
                identity["role"] = "owner"
                self.assertEqual(client.post(sales_path, json={**sales_payload, "confirmation": "yes"}).status_code, 422)
                wrong = {**sales_payload, "revenue_account_id": str(self.expense)}
                self.assertEqual(client.post(sales_path, json=wrong).status_code, 422)
                self.assertEqual(client.post(sales_path, json=sales_payload).json(),
                                 {"active": True, "scope": "test_only"})
                self.assertEqual(client.post(purchase_path, json=purchase_payload).json(),
                                 {"active": True, "scope": "test_only"})
                self.assertEqual(client.post(purchase_path, json=purchase_payload).status_code, 409)
            dependency = database.get_db(request)
            db = next(dependency)
            db.info["tenali_managed_schema"] = True
            try:
                invoice = BillingService(db).create_invoice(str(self.company), InvoiceCreate(
                    customer_party_id=self.party, invoice_date=date(2026, 1, 1),
                    idempotency_key=str(uuid4()), sales_gl_service_attestation=True,
                    billing_address="Synthetic buyer", place_of_supply="33 - Tamil Nadu",
                    lines=[{"description": "Service", "hsn": "9983", "quantity": "1", "rate": "100"}]),
                    commit=False)
                db.commit()
                invoice_row = db.execute(text("""select gst_total,document_data,sales_gl_voucher_id
                    from invoices where id=:id"""), {"id": invoice["id"]}).one()
                self.assertEqual(invoice_row.gst_total, 0)
                self.assertEqual(invoice_row.document_data["document_title"],
                                 "TAX INVOICE" if gst_registered else "BILL OF SUPPLY")
                sales_lines = db.execute(text("""select account_id,debit,credit from gl_lines
                    where voucher_id=:sale"""), {"sale": invoice_row.sales_gl_voucher_id}).all()
                self.assertCountEqual([tuple(row) for row in sales_lines],
                                      [(self.asset, 100, 0), (self.income, 0, 100)])
                purchase_input = PurchaseCreate(
                    vendor_party_id=self.party, purchase_date=date(2026, 1, 1), receipt_type="SERVICE",
                    bill_number="SERVICE-1",
                    idempotency_key=str(uuid4()), purchase_gl_service_attestation=True,
                    lines=[{"description": "Service", "hsn": "9983", "quantity": "1", "rate": "40"}])
                if self.revision_target == "090_test_service_policy_approval":
                    with self.assertRaises(HTTPException) as unavailable:
                        PurchasesService(db).create_purchase(str(self.company), purchase_input, commit=False)
                    self.assertEqual(unavailable.exception.status_code, 503)
                    db.rollback()
                    self.assertEqual(db.execute(text("select count(*) from purchases")).scalar_one(), 0)
                    return
                purchase = PurchasesService(db).create_purchase(str(self.company), purchase_input, commit=False)
                db.commit()
                rows = db.execute(text("""select account_id,debit,credit from gl_lines
                    where voucher_id in (:sale,:purchase)"""),
                    {"sale": invoice_row.sales_gl_voucher_id,
                     "purchase": purchase["purchase_gl_voucher_id"]}).all()
                self.assertCountEqual([tuple(row) for row in rows], [
                    (self.asset, 100, 0), (self.income, 0, 100),
                    (self.expense, 40, 0), (self.liability, 0, 40)])
                self.assertEqual(db.execute(text("select count(*) from invoices")).scalar_one(), 1)
                self.assertEqual(db.execute(text("select count(*) from purchases")).scalar_one(), 1)
                self.assertEqual(db.execute(text("select count(*) from gl_vouchers")).scalar_one(), 2)
            finally:
                dependency.close()

    def test_existing_business_flows_for_unregistered_tenant(self):
        self.exercise_business_flows(False)

    def test_existing_business_flows_for_registered_tenant_zero_tax_service(self):
        self.exercise_business_flows(True)

    def test_downgrade_does_not_pretend_to_reverse_activated_policies(self):
        from alembic import command
        from alembic.config import Config

        config = Config(str(fixture.ROOT / "api" / "alembic.ini"))
        config.set_main_option("script_location", str(fixture.ROOT / "api" / "alembic"))
        with self.assertRaises(NotImplementedError):
            command.downgrade(config, "089_reviewer_proof_gate")
        with self.engine.connect() as conn:
            self.assertEqual(conn.execute(text("select version_num from alembic_version")).scalar_one(),
                             self.revision_target)
