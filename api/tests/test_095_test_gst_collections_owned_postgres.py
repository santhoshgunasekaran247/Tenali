"""GST collections on a runner-owned disposable PostgreSQL cluster."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from decimal import Decimal
import os
from threading import Barrier
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

import test_094_test_gst_service_owned_postgres as gst
import test_borrowing_gl_review_postgres as fixture


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the owned PostgreSQL runner")
class TestGstCollections(unittest.TestCase):
    revision_target = "095_test_gst_collections"
    setUpClass = classmethod(gst.TestGstServicePosting.setUpClass.__func__)
    tearDownClass = classmethod(gst.TestGstServicePosting.tearDownClass.__func__)
    setUp = fixture.BorrowingGLReviewPostgresTests.setUp
    session = fixture.BorrowingGLReviewPostgresTests.session
    connection = gst.TestGstServicePosting.connection
    insert_session = gst.TestGstServicePosting.insert_session
    bind = gst.TestGstServicePosting.bind
    proof = gst.TestGstServicePosting.proof
    set_proof = gst.TestGstServicePosting.set_proof
    prepare_mapping = gst.TestGstServicePosting.prepare_mapping
    insert_invoice = gst.TestGstServicePosting.insert_invoice
    post = gst.TestGstServicePosting.post

    def prepare(self):
        self.bank, self.cash_ledger = uuid4(), uuid4()
        flags = patch.dict(os.environ, {
            "TENALI_GENERAL_LEDGER_ENABLED": "true", "TENALI_CASH_GL_ENABLED": "true",
            "TENALI_TEST_SALES_GST_ENABLED": "true",
            "TENALI_TEST_SALES_GST_COMPANY_IDS": str(self.company),
            "TENALI_TEST_GST_COLLECTION_ENABLED": "true",
            "TENALI_TEST_GST_COLLECTION_COMPANY_IDS": str(self.company),
        })
        flags.start()
        self.addCleanup(flags.stop)
        with self.engine.begin() as conn:
            conn.execute(text("""insert into gl_accounts(id,company_id,code,name,account_type)
                values(:ledger,:company,'BANK','Bank','asset')"""),
                {"ledger": self.cash_ledger, "company": self.company})
            conn.execute(text("""insert into accounts(id,company_id,nickname,account_type)
                values(:bank,:company,'Bank','bank')"""), {"bank": self.bank, "company": self.company})
            conn.execute(text("""insert into cash_gl_mappings(company_id,account_id,ledger_account_id)
                values(:company,:bank,:ledger)"""),
                {"company": self.company, "bank": self.bank, "ledger": self.cash_ledger})
            conn.execute(text("update companies set cash_gl_active=true where id=:company"), {"company": self.company})
            conn.execute(text("""insert into test_gst_collection_allowlist(company_id,reason)
                values(:company,'Disposable collection test')"""), {"company": self.company})
        cookie, mapping, _, _ = self.prepare_mapping()
        with self.connection() as conn:
            self.bind(conn)
            self.set_proof(conn, self.proof(conn, cookie))
            self.invoice = self.insert_invoice(conn)
            conn.execute(text("""update invoices set store_id=(
                select id from stores where company_id=:company and is_default) where id=:invoice"""),
                {"company": self.company, "invoice": self.invoice})
            self.voucher = self.post(conn, self.invoice, mapping).voucher_id
            self.receivable = conn.execute(text("select id from receivables where invoice_id=:invoice"),
                                           {"invoice": self.invoice}).scalar_one()

    def collect(self, amount, key):
        from app.schemas.collections import ReceivablePaymentCreate
        from app.services.collections_service import CollectionsService
        with self.session() as db:
            return CollectionsService(db).collect_receivable(str(self.receivable), str(self.company),
                ReceivablePaymentCreate(amount=Decimal(amount), account_id=self.bank, payment_mode="bank",
                                        payment_date=date(2026, 1, 2), idempotency_key=key), commit=False)

    def test_partial_full_retry_and_exact_cash_and_receivable_lines(self):
        self.prepare()
        first = self.collect("30.00", "gst-collection-one")
        from app.schemas.billing import InvoiceOut
        from app.services.billing_service import BillingService
        with self.session() as db:
            row = BillingService(db).list_invoices(str(self.company), invoice_id=str(self.invoice))["items"][0]
            self.assertEqual(row["test_sales_gst_voucher_id"], self.voucher)
            self.assertEqual(InvoiceOut.model_validate(row).test_sales_gst_voucher_id, self.voucher)
        self.assertEqual(self.collect("30.00", "gst-collection-one")["id"], first["id"])
        second = self.collect("88.00", "gst-collection-two")
        self.assertNotEqual(first["id"], second["id"])
        with self.session() as db:
            rows = db.execute(text("""select l.account_id,l.debit,l.credit from test_gst_collection_links x
                join account_transactions t on t.company_id=x.company_id and t.id=x.transaction_id
                join gl_lines l on l.company_id=t.company_id and l.voucher_id=t.cash_gl_voucher_id
                where x.company_id=:company and x.payment_id=:payment order by l.line_no"""),
                {"company": self.company, "payment": first["id"]}).all()
            self.assertEqual(rows, [(self.cash_ledger, Decimal("30"), 0), (self.asset, 0, Decimal("30"))])
            row = db.execute(text("""select i.amount_received,i.collection_status,r.amount_received,r.status
                from invoices i join receivables r on r.company_id=i.company_id and r.invoice_id=i.id
                where i.id=:id"""), {"id": self.invoice}).one()
            self.assertEqual(tuple(row), (Decimal("118"), "SETTLED", Decimal("118"), "SETTLED"))
        with self.assertRaises(HTTPException) as error:
            self.collect("1", "over-payment")
        self.assertEqual(error.exception.status_code, 422)
        with self.assertRaises(HTTPException) as error:
            self.collect("31", "gst-collection-one")
        self.assertEqual(error.exception.status_code, 409)

    def test_concurrent_same_key_and_overcollection(self):
        self.prepare()
        barrier = Barrier(2, timeout=15)
        def run(key):
            barrier.wait()
            try:
                return str(self.collect("70", key)["id"])
            except HTTPException as error:
                return error.status_code
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(run, ("same-key-123", "same-key-123")))
        self.assertEqual(results[0], results[1])
        barrier = Barrier(2, timeout=15)
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(list(pool.map(run, ("another-key-1", "another-key-2"))), [422, 422])

    def test_disabled_and_forged_evidence_are_rejected(self):
        self.prepare()
        for flag in ("TENALI_TEST_GST_COLLECTION_ENABLED", "TENALI_TEST_SALES_GST_ENABLED",
                     "TENALI_CASH_GL_ENABLED", "TENALI_GENERAL_LEDGER_ENABLED"):
            with self.subTest(flag=flag), patch.dict(os.environ, {flag: "false"}):
                with self.assertRaises(HTTPException) as error:
                    self.collect("10", "disabled-key")
                self.assertEqual(error.exception.status_code, 422)
        with self.session() as db:
            with self.assertRaises(DBAPIError), db.begin_nested():
                db.execute(text("""insert into receivable_payments
                    (company_id,receivable_id,account_id,amount,payment_mode,payment_date,idempotency_key)
                    values(:company,:receivable,:bank,10,'bank','2026-01-02','forged-key')"""),
                    {"company": self.company, "receivable": self.receivable, "bank": self.bank})
                db.execute(text("set constraints all immediate"))
            with self.assertRaises(DBAPIError), db.begin_nested():
                db.execute(text("update invoices set amount_received=10 where id=:id"), {"id": self.invoice})
                db.execute(text("set constraints all immediate"))
        self.collect("10", "immutable-key")
        with self.session() as db:
            for statement in (
                "delete from posting_requests where operation like 'receivable_collection:%'",
                "delete from test_gst_collection_links",
                "update receivable_payments set reversed_at=now() where receivable_id=:receivable",
            ):
                with self.subTest(statement=statement), self.assertRaises(DBAPIError), db.begin_nested():
                    db.execute(text(statement), {"receivable": self.receivable})

    def test_wrong_tenant_closed_period_and_rollback(self):
        self.prepare()
        with self.session(company=self.other, actor=self.staff, role="staff") as db:
            self.assertEqual(db.execute(text("select count(*) from test_gst_collection_links")).scalar_one(), 0)
            self.assertFalse(db.execute(text("select test_gst_collection_authorized(:company)"),
                                        {"company": self.company}).scalar_one())
        with self.engine.begin() as conn:
            conn.execute(text("""insert into accounting_period_locks(company_id,period_start,period_end)
                values(:company,'2026-01-02','2026-01-02')"""), {"company": self.company})
        with self.assertRaises(HTTPException):
            self.collect("10", "closed-period")
        from app.schemas.collections import ReceivablePaymentCreate
        from app.services.collections_service import CollectionsService
        with patch("app.services.collections_service.finish_posting", side_effect=RuntimeError("test rollback")):
            with self.assertRaisesRegex(RuntimeError, "test rollback"):
                with self.session() as db:
                    CollectionsService(db).collect_receivable(str(self.receivable), str(self.company),
                        ReceivablePaymentCreate(amount=Decimal("10"), account_id=self.bank, payment_mode="bank",
                            payment_date=date(2026, 1, 3), idempotency_key="failed-posting"), commit=False)
        with self.session() as db:
            self.assertEqual(db.execute(text("select count(*) from receivable_payments")).scalar_one(), 0)
            self.assertEqual(db.execute(text("select count(*) from test_gst_collection_links")).scalar_one(), 0)
            self.assertEqual(db.execute(text("select count(*) from account_transactions")).scalar_one(), 0)

    def test_same_account_refund_reverses_collection_before_cancellation(self):
        from app.schemas.accounts import TransactionReverseCreate
        from app.schemas.general_ledger import VoucherReversal
        from app.services import general_ledger
        from app.services.accounts_service import AccountsService
        from app.services.document_cancellation import Cancellation, cancel_document

        self.prepare()
        payment = self.collect("10", "paid-invoice-1")
        with self.session() as db:
            transaction = db.execute(text("""select transaction_id from test_gst_collection_links
                where payment_id=:payment"""), {"payment": payment["id"]}).scalar_one()
            for reverse in (False, True):
                with self.subTest(reverse=reverse), self.assertRaises(HTTPException) as error:
                    cancel_document(db, str(self.company), "invoice", str(self.invoice),
                        Cancellation(reason="Test", cancellation_date=date(2026, 1, 3),
                                     reverse_payments=reverse), commit=False)
                self.assertIn("Sales returns", error.exception.detail)
            with self.assertRaises(DBAPIError), db.begin_nested():
                general_ledger.reverse_voucher(db, str(self.company), self.voucher, VoucherReversal(
                    voucher_date=date(2026, 1, 3), description="Attempt to cancel a paid invoice",
                    source_type="test_sales_gst_cancellation", source_id=str(self.invoice)))
                db.execute(text("""update receivables set status='SETTLED',updated_at=now()
                    where id=:id"""), {"id": self.receivable})
                db.execute(text("""update invoices set status='CANCELLED',cancelled_at='2026-01-03',
                    cancellation_reason='Test' where id=:id"""), {"id": self.invoice})
            self.assertEqual(db.execute(text("select amount_received from invoices where id=:id"),
                                        {"id": self.invoice}).scalar_one(), Decimal("10"))
            reversal = AccountsService(db).reverse_transaction(str(transaction), str(self.company),
                TransactionReverseCreate(transaction_date=date(2026, 1, 3)), commit=False)
            reversed_id = reversal["reversal_transaction"]["id"]
        with self.session() as db:
            lines = db.execute(text("""select l.account_id,l.debit,l.credit from account_transactions t
                join gl_lines l on l.company_id=t.company_id and l.voucher_id=t.cash_gl_voucher_id
                where t.id=:id order by l.line_no"""), {"id": reversed_id}).all()
            self.assertEqual(lines, [(self.cash_ledger, 0, Decimal("10")), (self.asset, Decimal("10"), 0)])
            row = db.execute(text("""select i.amount_received,i.collection_status,r.amount_received,r.status
                from invoices i join receivables r on r.company_id=i.company_id and r.invoice_id=i.id
                where i.id=:id"""), {"id": self.invoice}).one()
            self.assertEqual(tuple(row), (0, "UNPAID", 0, "UNPAID"))
            with self.assertRaises(HTTPException) as error:
                cancel_document(db, str(self.company), "invoice", str(self.invoice),
                    Cancellation(reason="Too early", cancellation_date=date(2026, 1, 2)), commit=False)
            self.assertIn("cannot precede a linked payment reversal", error.exception.detail)
            cancelled = cancel_document(db, str(self.company), "invoice", str(self.invoice),
                Cancellation(reason="Refunded", cancellation_date=date(2026, 1, 4)), commit=False)
            self.assertEqual(cancelled["status"], "CANCELLED")
        with self.session() as db:
            self.assertEqual(db.execute(text("select status from invoices where id=:id"),
                                        {"id": self.invoice}).scalar_one(), "CANCELLED")
            self.assertEqual(db.execute(text("select count(*) from refund_settlements")).scalar_one(), 0)
        with self.assertRaises(HTTPException) as error:
            self.collect("10", "paid-invoice-1")
        self.assertEqual(error.exception.status_code, 422)

    def test_refund_is_atomic_and_requires_enabled_flags_and_open_period(self):
        from app.schemas.accounts import TransactionReverseCreate
        from app.services.accounts_service import AccountsService

        self.prepare()
        payment = self.collect("10", "refund-atomic-key")
        with self.session() as db:
            transaction = db.execute(text("""select transaction_id from test_gst_collection_links
                where payment_id=:payment"""), {"payment": payment["id"]}).scalar_one()
        for flag in ("TENALI_TEST_GST_COLLECTION_ENABLED", "TENALI_TEST_SALES_GST_ENABLED",
                     "TENALI_CASH_GL_ENABLED", "TENALI_GENERAL_LEDGER_ENABLED"):
            with self.subTest(flag=flag), patch.dict(os.environ, {flag: "false"}):
                with self.assertRaises(HTTPException):
                    with self.session() as db:
                        AccountsService(db).reverse_transaction(str(transaction), str(self.company),
                            TransactionReverseCreate(transaction_date=date(2026, 1, 3)), commit=False)
        with self.engine.begin() as conn:
            conn.execute(text("""insert into accounting_period_locks(company_id,period_start,period_end)
                values(:company,'2026-01-03','2026-01-03')"""), {"company": self.company})
        with self.assertRaises(HTTPException):
            with self.session() as db:
                AccountsService(db).reverse_transaction(str(transaction), str(self.company),
                    TransactionReverseCreate(transaction_date=date(2026, 1, 3)), commit=False)
        with patch.object(AccountsService, "_apply_source_reversal_effects", return_value=None):
            with self.assertRaises(DBAPIError):
                with self.session() as db:
                    AccountsService(db).reverse_transaction(str(transaction), str(self.company),
                        TransactionReverseCreate(transaction_date=date(2026, 1, 4)), commit=False)
        with self.session() as db:
            self.assertEqual(db.execute(text("""select count(*) from account_transactions
                where reversal_of_transaction_id=:transaction"""), {"transaction": transaction}).scalar_one(), 0)
            self.assertEqual(db.execute(text("select amount_received from invoices where id=:invoice"),
                                        {"invoice": self.invoice}).scalar_one(), Decimal("10"))

    def test_actual_collection_refund_cannot_be_future_dated(self):
        from app.schemas.accounts import TransactionReverseCreate
        from app.services.accounts_service import AccountsService

        self.prepare()
        payment = self.collect("10", "future-refund")
        with self.session() as db:
            transaction = db.execute(text("""select transaction_id from test_gst_collection_links
               where payment_id=:payment"""), {"payment": payment["id"]}).scalar_one()
            future = db.execute(text("select current_date")).scalar_one() + timedelta(days=1)
            with self.assertRaises(HTTPException) as error:
               AccountsService(db).reverse_transaction(str(transaction), str(self.company),
                   TransactionReverseCreate(transaction_date=future), commit=False)
            self.assertEqual(error.exception.status_code, 422)
            with self.assertRaises(DBAPIError) as sql_error, db.begin_nested():
               db.execute(text("""insert into account_transactions
                   (company_id,from_account_id,amount,payment_mode,transaction_date,source_type,source_id,reversal_of_transaction_id)
                   values(:company,:bank,10,'bank',current_date+1,'reversal',:original,:original)"""),
                   {"company": self.company, "bank": self.bank, "original": transaction})
            self.assertIn("actual test GST refund cannot be future dated", str(sql_error.exception))

    def test_concurrent_refunds_reverse_one_collection_only(self):
        from app.schemas.accounts import TransactionReverseCreate
        from app.services.accounts_service import AccountsService

        self.prepare()
        first = self.collect("40", "first-refund-key")
        self.collect("30", "remaining-collection-key")
        with self.session() as db:
            transaction = db.execute(text("""select transaction_id from test_gst_collection_links
                where payment_id=:payment"""), {"payment": first["id"]}).scalar_one()
        barrier = Barrier(2, timeout=15)

        def reverse():
            barrier.wait()
            try:
                with self.session() as db:
                    result = AccountsService(db).reverse_transaction(str(transaction), str(self.company),
                        TransactionReverseCreate(transaction_date=date(2026, 1, 3)), commit=False)
                return str(result["reversal_transaction"]["id"])
            except HTTPException as error:
                return error.status_code

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: reverse(), range(2)))
        self.assertIsInstance(results[0], str)
        self.assertEqual(results[0], results[1])
        with self.session() as db:
            self.assertEqual(db.execute(text("""select count(*) from account_transactions
                where company_id=:company and reversal_of_transaction_id=:transaction"""),
                {"company": self.company, "transaction": transaction}).scalar_one(), 1)
            row = db.execute(text("""select i.amount_received,i.collection_status,r.amount_received,r.status
                from invoices i join receivables r on r.company_id=i.company_id and r.invoice_id=i.id
                where i.id=:invoice"""), {"invoice": self.invoice}).one()
            self.assertEqual(tuple(row), (Decimal("30"), "PARTIAL", Decimal("30"), "PARTIAL"))

    def test_three_tenant_collections_and_refunds_remain_isolated(self):
        from app.schemas.accounts import TransactionReverseCreate
        from app.services.accounts_service import AccountsService

        tenants = [self]
        self.prepare()
        for _ in range(2):
            tenant = type(self)("runTest")
            tenant.setUp()
            self.addCleanup(tenant.doCleanups)
            tenant.prepare()
            tenants.append(tenant)
        company_ids = ",".join(str(tenant.company) for tenant in tenants)
        with patch.dict(os.environ, {"TENALI_TEST_SALES_GST_COMPANY_IDS": company_ids,
                                     "TENALI_TEST_GST_COLLECTION_COMPANY_IDS": company_ids}):
            for index, tenant in enumerate(tenants):
                payment = tenant.collect(str(10 + index), f"tenant-collection-{index}")
                with tenant.session() as db:
                    tenant.transaction = db.execute(text("""select transaction_id from test_gst_collection_links
                        where payment_id=:payment"""), {"payment": payment["id"]}).scalar_one()

            for tenant in tenants:
                with tenant.session() as db:
                    self.assertEqual(db.execute(text("select count(*) from test_gst_collection_links")).scalar_one(), 1)
                    for other in tenants:
                        if other is not tenant:
                            self.assertIsNone(db.execute(text("""select transaction_id from test_gst_collection_links
                                where transaction_id=:id"""), {"id": other.transaction}).scalar_one_or_none())
                            with self.assertRaises(HTTPException):
                                AccountsService(db).reverse_transaction(str(other.transaction), str(tenant.company),
                                    TransactionReverseCreate(transaction_date=date(2026, 1, 3)), commit=False)
                    AccountsService(db).reverse_transaction(str(tenant.transaction), str(tenant.company),
                        TransactionReverseCreate(transaction_date=date(2026, 1, 3)), commit=False)

            for tenant in tenants:
                with tenant.session() as db:
                    self.assertEqual(db.execute(text("""select amount_received from invoices where id=:invoice"""),
                                                {"invoice": tenant.invoice}).scalar_one(), Decimal(0))
                    self.assertEqual(db.execute(text("""select count(*) from account_transactions
                        where reversal_of_transaction_id=:transaction"""),
                        {"transaction": tenant.transaction}).scalar_one(), 1)

    def test_collection_history_is_scoped_paged_and_reflects_refund(self):
        from fastapi import FastAPI, Request
        from fastapi.testclient import TestClient
        from app.api.routes import collections
        from app.schemas.accounts import TransactionReverseCreate
        from app.services.accounts_service import AccountsService
        from app.services.collections_service import CollectionsService

        self.prepare()
        first = self.collect("40", "history-first")
        second = self.collect("30", "history-second")
        with self.session() as db:
            page = CollectionsService(db).list_test_gst_collections(str(self.receivable), str(self.company), 1)
            self.assertEqual(len(page["items"]), 1)
            self.assertIsNotNone(page["next_cursor"])
            next_page = CollectionsService(db).list_test_gst_collections(
                str(self.receivable), str(self.company), 1, page["next_cursor"])
            items = page["items"] + next_page["items"]
            self.assertEqual({item["amount"] for item in items}, {"40.00", "30.00"})
            self.assertEqual({str(item["id"]) for item in items}, {str(first["id"]), str(second["id"])})
            selected = next(item for item in items if str(item["id"]) == str(first["id"]))
            self.assertEqual(selected["account_name"], "Bank")
            AccountsService(db).reverse_transaction(str(selected["transaction_id"]), str(self.company),
                TransactionReverseCreate(transaction_date=date(2026, 1, 3)), commit=False)
        with self.session() as db:
            page = CollectionsService(db).list_test_gst_collections(str(self.receivable), str(self.company), 25)
            selected = next(item for item in page["items"] if str(item["id"]) == str(first["id"]))
            self.assertIsNotNone(selected["reversed_at"])
            self.assertEqual(selected["reversal_date"], date(2026, 1, 3))
        with self.session() as db:
            db.info["tenant_context"]["role"] = "staff"
            db.info["tenant_context"]["store_ids"] = [str(uuid4())]
            with self.assertRaises(HTTPException) as error:
                CollectionsService(db).list_test_gst_collections(str(self.receivable), str(self.company), 25)
            self.assertEqual(error.exception.status_code, 404)
        with patch.dict(os.environ, {"TENALI_TEST_GST_COLLECTION_ENABLED": "false"}):
            with self.session() as db, self.assertRaises(HTTPException):
                CollectionsService(db).list_test_gst_collections(str(self.receivable), str(self.company), 25)
        app = FastAPI()
        app.include_router(collections.router)

        def dependency():
            with self.session() as db:
                yield db

        app.dependency_overrides[collections.get_db] = dependency

        @app.middleware("http")
        async def tenant(request: Request, call_next):
            request.state.tenant = {"company_id": str(self.company), "user_id": str(self.owner), "role": "owner"}
            return await call_next(request)

        response = TestClient(app).get(f"/receivables/{self.receivable}/test-gst-collections")
        self.assertEqual(response.status_code, 200)
        history = response.json()["items"]
        self.assertEqual({item["amount"] for item in history}, {"40.00", "30.00"})
        self.assertIsNotNone(next(item for item in history if item["id"] == str(first["id"]))["reversed_at"])

    def test_existing_zero_tax_service_collection_and_reversal_still_work(self):
        from app.schemas.accounts import TransactionReverseCreate
        from app.schemas.billing import InvoiceCreate, InvoiceLineCreate
        from app.schemas.collections import ReceivablePaymentCreate
        from app.services.accounts_service import AccountsService
        from app.services.billing_service import BillingService
        from app.services.collections_service import CollectionsService

        bank, bank_ledger, income = uuid4(), uuid4(), uuid4()
        flags = {"TENALI_GENERAL_LEDGER_ENABLED": "true", "TENALI_CASH_GL_ENABLED": "true",
                 "TENALI_SALES_GL_ENABLED": "true", "TENALI_SALES_COLLECTION_GL_ENABLED": "true",
                 "TENALI_SALES_COLLECTION_GL_TEST_COMPANY_IDS": str(self.company)}
        with self.engine.begin() as conn:
            store = conn.execute(text("select id from stores where company_id=:company"),
                                 {"company": self.company}).scalar_one()
            conn.execute(text("""update companies set gst_registered=false,address='Synthetic seller',
                cash_gl_active=true where id=:company"""), {"company": self.company})
            conn.execute(text("""insert into accounts(id,company_id,nickname,account_type)
                values(:id,:company,'Bank','bank')"""), {"id": bank, "company": self.company})
            conn.execute(text("""insert into gl_accounts(id,company_id,code,name,account_type)
                values(:bank,:company,'BANK','Bank','asset'),(:income,:company,'INCOME','Income','income')"""),
                {"bank": bank_ledger, "income": income, "company": self.company})
            conn.execute(text("""insert into cash_gl_mappings(company_id,account_id,ledger_account_id)
                values(:company,:bank,:ledger)"""),
                {"company": self.company, "bank": bank, "ledger": bank_ledger})
            conn.execute(text("""insert into sales_gl_policies
                (company_id,receivable_account_id,revenue_account_id,reviewed_by,service_only,zero_tax_only,active)
                values(:company,:ar,:income,:owner,true,true,true)"""),
                {"company": self.company, "ar": self.asset, "income": income, "owner": self.owner})
            conn.execute(text("""insert into sales_collection_gl_test_allowlist(company_id,reason)
                values(:company,'Regression test')"""), {"company": self.company})
        with patch.dict(os.environ, flags):
            with self.session() as db:
                invoice = BillingService(db).create_invoice(str(self.company), InvoiceCreate(
                    customer_party_id=self.party, store_id=store, invoice_date=date(2026, 1, 1),
                    idempotency_key=str(uuid4()), sales_gl_service_attestation=True,
                    billing_address="Customer address", place_of_supply="29 - Karnataka",
                    lines=[InvoiceLineCreate(description="Consulting", quantity=1, rate=Decimal("100"))]),
                    commit=False)
            with self.session() as db:
                receivable = db.execute(text("select id from receivables where invoice_id=:invoice"),
                                        {"invoice": invoice["id"]}).scalar_one()
                payment = CollectionsService(db).collect_receivable(str(receivable), str(self.company),
                    ReceivablePaymentCreate(amount=Decimal("40"), account_id=bank, payment_mode="bank",
                        payment_date=date(2026, 1, 2), idempotency_key="zero-tax-collection"), commit=False)
            with self.session() as db:
                transaction = db.execute(text("select transaction_id from sales_collection_gl_links where payment_id=:id"),
                                         {"id": payment["id"]}).scalar_one()
                AccountsService(db).reverse_transaction(str(transaction), str(self.company),
                    TransactionReverseCreate(transaction_date=date(2026, 1, 3)), commit=False)
            with self.session() as db:
                self.assertEqual(db.execute(text("select amount_received from invoices where id=:id"),
                                            {"id": invoice["id"]}).scalar_one(), 0)


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the owned PostgreSQL runner")
class TestGstServiceAtCollectionRevision(gst.TestGstServicePosting):
    revision_target = "095_test_gst_collections"


if __name__ == "__main__":
    unittest.main()
