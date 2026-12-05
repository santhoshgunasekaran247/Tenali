"""Restricted service-invoice collection integration on a disposable cluster."""
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from datetime import date
from decimal import Decimal
import os
from threading import Barrier, Event
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import event, text
from sqlalchemy.exc import DBAPIError

import test_mixed_gl_postgres as support


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the isolated PostgreSQL runner")
class SalesGLCollectionPostgresTests(unittest.TestCase):
    session = support.MixedGLPostgresTests.session

    @classmethod
    def setUpClass(cls):
        support.MixedGLPostgresTests.setUpClass.__func__(cls)
        try:
            from alembic import command
            from alembic.config import Config
            root = support.borrowing_tests.support.ROOT
            cfg = Config(str(root / "api" / "alembic.ini"))
            cfg.set_main_option("script_location", str(root / "api" / "alembic"))
            if os.environ.get("DATABASE_URL") != os.environ.get("BORROWING_GL_TEST_URL"):
                raise RuntimeError("DATABASE_URL changed before migration")
            command.upgrade(cfg, "083_sales_gl_collections")
        except BaseException:
            support.MixedGLPostgresTests.tearDownClass.__func__(cls)
            raise

    @classmethod
    def tearDownClass(cls):
        support.MixedGLPostgresTests.tearDownClass.__func__(cls)

    def setUp(self):
        support.MixedGLPostgresTests.setUp(self)
        self.ar, self.income = uuid4(), uuid4()
        flags = patch.dict(os.environ, {
            "TENALI_SALES_GL_ENABLED": "true", "TENALI_SALES_COLLECTION_GL_ENABLED": "true",
            "TENALI_SALES_COLLECTION_GL_TEST_COMPANY_IDS": str(self.company),
        })
        flags.start()
        self.addCleanup(flags.stop)
        with self.engine.begin() as conn:
            self.store = conn.execute(text("select id from stores where company_id=:company"),
                                      {"company": self.company}).scalar_one()
            conn.execute(text("update companies set gst_registered=false,address='Seller address' where id=:company"),
                         {"company": self.company})
            conn.execute(text("""insert into gl_accounts(id,company_id,code,name,account_type)
                values(:ar,:company,'AR','Receivable','asset'),(:income,:company,'REV','Revenue','income')"""),
                {"ar": self.ar, "income": self.income, "company": self.company})
            conn.execute(text("""insert into sales_gl_policies
                (company_id,receivable_account_id,revenue_account_id,reviewed_by,service_only,zero_tax_only,active)
                values(:company,:ar,:income,:owner,true,true,true)"""),
                {"company": self.company, "ar": self.ar, "income": self.income, "owner": self.owner})
            conn.execute(text("""insert into sales_collection_gl_test_allowlist(company_id,reason)
                values(:company,'Disposable collection test')"""), {"company": self.company})
        from app.schemas.billing import InvoiceCreate, InvoiceLineCreate
        from app.services.billing_service import BillingService
        with self.session() as db:
            invoice = BillingService(db).create_invoice(str(self.company), InvoiceCreate(
                customer_party_id=self.party, store_id=self.store, invoice_date=date(2026, 1, 1),
                idempotency_key=str(uuid4()), sales_gl_service_attestation=True,
                billing_address="Customer address", place_of_supply="29 - Karnataka",
                lines=[InvoiceLineCreate(description="Consulting", quantity=1, rate=Decimal("100"))]),
                commit=False)
        self.invoice_id = invoice["id"]
        with self.session() as db:
            self.receivable_id = db.execute(text("select id from receivables where invoice_id=:invoice"),
                                            {"invoice": self.invoice_id}).scalar_one()

    def collect(self, amount, key):
        from app.schemas.collections import ReceivablePaymentCreate
        from app.services.collections_service import CollectionsService
        with self.session() as db:
            return CollectionsService(db).collect_receivable(str(self.receivable_id), str(self.company),
                ReceivablePaymentCreate(amount=Decimal(amount), account_id=self.bank, payment_mode="bank",
                                        payment_date=date(2026, 1, 2), idempotency_key=key), commit=False)

    def test_partial_collection_retry_and_exact_reversal(self):
        from app.schemas.accounts import TransactionReverseCreate
        first = self.collect("30", "collection-one")
        self.assertEqual(self.collect("30", "collection-one")["id"], first["id"])
        second = self.collect("70", "collection-two")
        with self.session() as db:
            rows = db.execute(text("""select t.id,t.cash_gl_voucher_id,l.account_id,l.debit,l.credit
                from account_transactions t join gl_lines l on l.company_id=t.company_id
                  and l.voucher_id=t.cash_gl_voucher_id
                where t.company_id=:company and t.source_type='receivable_payment' and t.source_id=:payment
                order by l.line_no"""), {"company": self.company, "payment": first["id"]}).all()
            self.assertEqual([(row.account_id, row.debit, row.credit) for row in rows],
                             [(self.cash_ledger, Decimal("30"), Decimal(0)),
                              (self.ar, Decimal(0), Decimal("30"))])
            self.assertEqual(db.execute(text("select amount_received from invoices where id=:id"),
                                        {"id": self.invoice_id}).scalar_one(), Decimal("100"))
            reversal = self.AccountsService(db).reverse_transaction(
                str(rows[0].id), str(self.company),
                TransactionReverseCreate(transaction_date=date(2026, 1, 3)), commit=False)
        with self.session() as db:
            lines = db.execute(text("""select l.account_id,l.debit,l.credit from account_transactions t
                join gl_lines l on l.company_id=t.company_id and l.voucher_id=t.cash_gl_voucher_id
                where t.id=:id order by l.line_no"""),
                {"id": reversal["reversal_transaction"]["id"]}).all()
            self.assertEqual(lines, [(self.cash_ledger, Decimal(0), Decimal("30")),
                                     (self.ar, Decimal("30"), Decimal(0))])
            self.assertEqual(db.execute(text("select amount_received from invoices where id=:id"),
                                        {"id": self.invoice_id}).scalar_one(), Decimal("70"))
        with self.assertRaises(HTTPException) as error:
            self.collect("30", "collection-one")
        self.assertEqual(error.exception.status_code, 409)
        self.assertNotEqual(first["id"], second["id"])

    def test_concurrent_retry_and_overcollection(self):
        gate = Barrier(2, timeout=15)
        def submit(key):
            gate.wait()
            try:
                return self.collect("60", key)["id"]
            except HTTPException as error:
                return error.status_code
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(submit, ("same-key", "same-key")))
        self.assertEqual(results[0], results[1])
        gate = Barrier(2, timeout=15)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(submit, ("different-one", "different-two")))
        self.assertEqual(results, [422, 422])
        with self.assertRaises(HTTPException) as error:
            self.collect("61", "same-key")
        self.assertEqual(error.exception.status_code, 409)

    def test_concurrent_distinct_collections_cannot_exceed_invoice(self):
        gate = Barrier(2, timeout=15)
        def submit(key):
            gate.wait()
            try:
                self.collect("60", key)
                return 201
            except HTTPException as error:
                return error.status_code
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted(pool.map(submit, ("first", "second"))), [201, 422])
        with self.session() as db:
            self.assertEqual(db.execute(text("select amount_received from invoices where id=:id"),
                                        {"id": self.invoice_id}).scalar_one(), Decimal("60"))

    def test_disabled_or_unallowlisted_collection_is_rejected(self):
        for flags, status in (
            ({"TENALI_SALES_COLLECTION_GL_ENABLED": "false"}, 422),
            ({"TENALI_SALES_GL_ENABLED": "false"}, 422),
            ({"TENALI_CASH_GL_ENABLED": "false"}, 422),
            ({"TENALI_GENERAL_LEDGER_ENABLED": "false"}, 422),
            ({"TENALI_SALES_COLLECTION_GL_TEST_COMPANY_IDS": ""}, 403),
        ):
            with self.subTest(flags=flags), patch.dict(os.environ, flags):
                with self.assertRaises(HTTPException) as error:
                    self.collect("20", "disabled")
                self.assertEqual(error.exception.status_code, status)
        with self.engine.begin() as conn:
            conn.execute(text("delete from sales_collection_gl_test_allowlist where company_id=:company"),
                         {"company": self.company})
        with self.assertRaises(HTTPException) as error:
            self.collect("20", "not-allowed")
        self.assertEqual(error.exception.status_code, 403)

    def test_flag_shutdown_cannot_reverse_without_ledger(self):
        from app.schemas.accounts import TransactionReverseCreate

        self.collect("20", "before-shutdown")
        with self.session() as db:
            transaction = db.execute(text("""select id from account_transactions
                where company_id=:company and source_type='receivable_payment'"""),
                {"company": self.company}).scalar_one()
        for flag in ("TENALI_SALES_COLLECTION_GL_ENABLED", "TENALI_SALES_GL_ENABLED",
                     "TENALI_CASH_GL_ENABLED", "TENALI_GENERAL_LEDGER_ENABLED"):
            with self.subTest(flag=flag), patch.dict(os.environ, {flag: "false"}):
                with self.assertRaises(HTTPException):
                    with self.session() as db:
                        self.AccountsService(db).reverse_transaction(str(transaction), str(self.company),
                            TransactionReverseCreate(transaction_date=date(2026, 1, 3)), commit=False)
        with self.session() as db:
            self.assertEqual(db.execute(text("select amount_received from invoices where id=:id"),
                                        {"id": self.invoice_id}).scalar_one(), Decimal("20"))
            self.assertEqual(db.execute(text("""select count(*) from account_transactions
                where company_id=:company and reversal_of_transaction_id=:transaction"""),
                {"company": self.company, "transaction": transaction}).scalar_one(), 0)

    def test_closed_period_and_failed_post_are_atomic(self):
        with self.engine.begin() as conn:
            conn.execute(text("""insert into accounting_period_locks(company_id,period_start,period_end)
                values(:company,'2026-01-02','2026-01-02')"""), {"company": self.company})
        with self.assertRaises(HTTPException):
            self.collect("20", "closed")
        with patch("app.services.collections_service.finish_posting", side_effect=RuntimeError("test rollback")):
            from app.schemas.collections import ReceivablePaymentCreate
            from app.services.collections_service import CollectionsService
            with self.assertRaisesRegex(RuntimeError, "test rollback"):
                with self.session() as db:
                    CollectionsService(db).collect_receivable(str(self.receivable_id), str(self.company),
                        ReceivablePaymentCreate(amount=Decimal("20"), account_id=self.bank, payment_mode="bank",
                            payment_date=date(2026, 1, 3), idempotency_key="rollback"), commit=False)
        with self.session() as db:
            self.assertEqual(db.execute(text("select count(*) from receivable_payments")).scalar_one(), 0)
            self.assertEqual(db.execute(text("select count(*) from account_transactions")).scalar_one(), 0)
            self.assertEqual(db.execute(text("select amount_received from invoices where id=:id"),
                                        {"id": self.invoice_id}).scalar_one(), 0)

    def test_collection_waits_for_period_close_and_then_rejects(self):
        from app.services.general_ledger import lock_ledger_period

        started = Event()
        with self.session() as closing:
            lock_ledger_period(closing, str(self.company))
            closing.execute(text("""insert into accounting_period_locks(company_id,period_start,period_end)
                values(:company,'2026-01-02','2026-01-02')"""), {"company": self.company})
            def post():
                started.set()
                return self.collect("20", "close-race")

            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(post)
                try:
                    self.assertTrue(started.wait(5))
                    with self.assertRaises(FutureTimeout):
                        future.result(timeout=0.25)
                finally:
                    closing.commit()
                with self.assertRaises(HTTPException) as error:
                    future.result(timeout=10)
                self.assertEqual(error.exception.status_code, 422)
        with self.session() as db:
            self.assertEqual(db.execute(text("select count(*) from receivable_payments")).scalar_one(), 0)
            self.assertEqual(db.execute(text("select count(*) from account_transactions")).scalar_one(), 0)
            self.assertEqual(db.execute(text("select amount_received from invoices where id=:id"),
                                        {"id": self.invoice_id}).scalar_one(), 0)

    def test_period_close_waits_for_collection_to_commit(self):
        from app.schemas.accounts import PeriodLockCreate
        from app.schemas.collections import ReceivablePaymentCreate
        from app.services.collections_service import CollectionsService

        started = Event()
        with self.session() as posting:
            CollectionsService(posting).collect_receivable(str(self.receivable_id), str(self.company),
                ReceivablePaymentCreate(amount=Decimal("20"), account_id=self.bank, payment_mode="bank",
                    payment_date=date(2026, 1, 2), idempotency_key="post-before-close"), commit=False)
            def close():
                with self.session() as db:
                    started.set()
                    return self.AccountsService(db).close_period(str(self.company), PeriodLockCreate(
                        period_start=date(2026, 1, 2), period_end=date(2026, 1, 2)))

            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(close)
                try:
                    self.assertTrue(started.wait(5))
                    with self.assertRaises(FutureTimeout):
                        future.result(timeout=0.25)
                finally:
                    posting.commit()
                self.assertTrue(future.result(timeout=10)["is_active"])
        with self.session() as db:
            self.assertEqual(db.execute(text("select amount_received from invoices where id=:id"),
                                        {"id": self.invoice_id}).scalar_one(), Decimal("20"))
            self.assertEqual(db.execute(text("select count(*) from receivable_payments")).scalar_one(), 1)

    def test_direct_sql_cannot_create_unlinked_payment_or_change_retry(self):
        with self.assertRaises(DBAPIError):
            with self.session() as db:
                db.execute(text("""insert into receivable_payments
                    (company_id,receivable_id,account_id,amount,payment_mode,payment_date,idempotency_key)
                    values(:company,:receivable,:account,10,'bank','2026-01-02','forged')"""),
                    {"company": self.company, "receivable": self.receivable_id, "account": self.bank})
        payment = self.collect("20", "immutable")
        with self.assertRaises(DBAPIError):
            with self.session() as db:
                db.execute(text("""update posting_requests set payload_hash='tampered'
                    where company_id=:company and request_key='immutable'"""), {"company": self.company})
        with self.assertRaises(DBAPIError):
            with self.session() as db:
                db.execute(text("update invoices set amount_received=21 where id=:id"), {"id": self.invoice_id})
        self.assertEqual(self.collect("20", "immutable")["id"], payment["id"])

    def test_collection_cash_mode_and_reference_must_match_at_commit(self):
        from app.schemas.collections import ReceivablePaymentCreate
        from app.services.collections_service import CollectionsService

        for field, value, reference in (("payment_mode", "cash", "original"),
                                        ("reference", "different", "original"),
                                        ("reference", None, "original"),
                                        ("reference", "different", None)):
            with self.subTest(field=field, value=value, reference=reference):
                def mismatch(conn, cursor, statement, parameters, context, executemany):
                    if "insert into account_transactions" in statement.lower():
                        parameters = dict(parameters, **{field: value})
                    return statement, parameters

                with self.assertRaisesRegex(DBAPIError, "Collection requires its exact payment"):
                    with self.session() as db:
                        event.listen(db.connection(), "before_cursor_execute", mismatch, retval=True)
                        CollectionsService(db).collect_receivable(str(self.receivable_id), str(self.company),
                            ReceivablePaymentCreate(amount=Decimal("10"), account_id=self.bank,
                                payment_mode="bank", reference=reference, payment_date=date(2026, 1, 2),
                                idempotency_key=f"mismatch-{field}"), commit=False)
        self.collect("10", "valid-after-mismatch")

    def test_duplicate_cash_movement_for_one_payment_is_rejected(self):
        self.collect("20", "duplicate-guard")
        with self.assertRaises(DBAPIError):
            with self.session() as db:
                original = db.execute(text("""select * from account_transactions where company_id=:company
                    and source_type='receivable_payment'"""), {"company": self.company}).mappings().one()
                duplicate = db.execute(text("""insert into account_transactions
                    (company_id,to_account_id,amount,payment_mode,transaction_date,source_type,source_id,description)
                    values(:company,:account,:amount,:mode,:day,'receivable_payment',:source,'duplicate')
                    returning id,from_account_id,to_account_id,amount,transaction_date,description"""),
                    {"company": self.company, "account": original["to_account_id"], "amount": original["amount"],
                     "mode": original["payment_mode"], "day": original["transaction_date"],
                     "source": original["source_id"]}).mappings().one()
                self.cash_gl.post(db, self.company, duplicate, self.ar)

    def test_cancellation_requires_collections_reversed(self):
        from app.schemas.accounts import TransactionReverseCreate
        from app.services.document_cancellation import Cancellation, cancel_document
        self.collect("20", "cancel-test")
        with self.assertRaises(HTTPException) as error:
            with self.session() as db:
                cancel_document(db, str(self.company), "invoice", str(self.invoice_id),
                    Cancellation(reason="Void", cancellation_date=date(2026, 1, 4), reverse_payments=True), commit=False)
        self.assertEqual(error.exception.status_code, 422)
        with self.session() as db:
            transaction = db.execute(text("select id from account_transactions where source_type='receivable_payment'")).scalar_one()
            self.AccountsService(db).reverse_transaction(str(transaction), str(self.company),
                TransactionReverseCreate(transaction_date=date(2026, 1, 3)), commit=False)
        with self.assertRaises(HTTPException) as error:
            with self.session() as db:
                cancel_document(db, str(self.company), "invoice", str(self.invoice_id),
                    Cancellation(reason="Void", cancellation_date=date(2026, 1, 2)), commit=False)
        self.assertEqual(error.exception.status_code, 422)
        from app.schemas.general_ledger import VoucherReversal
        from app.services import general_ledger
        with self.assertRaises(DBAPIError):
            with self.session() as db:
                voucher = db.execute(text("select sales_gl_voucher_id from invoices where id=:id"),
                                     {"id": self.invoice_id}).scalar_one()
                general_ledger.reverse_voucher(db, self.company, voucher, VoucherReversal(
                    voucher_date=date(2026, 1, 2), description="Premature cancellation",
                    source_type="sales_invoice_cancellation", source_id=str(self.invoice_id)))
                db.execute(text("update receivables set status='SETTLED' where id=:id"),
                           {"id": self.receivable_id})
                db.execute(text("""update invoices set status='CANCELLED',cancelled_at='2026-01-02',
                    cancellation_reason='Void' where id=:id"""), {"id": self.invoice_id})
        with self.session() as db:
            result = cancel_document(db, str(self.company), "invoice", str(self.invoice_id),
                Cancellation(reason="Void", cancellation_date=date(2026, 1, 4)), commit=False)
            self.assertEqual(result["status"], "CANCELLED")

    def test_reversal_closed_period_and_retry(self):
        from app.schemas.accounts import TransactionReverseCreate
        self.collect("20", "reverse-test")
        with self.engine.begin() as conn:
            conn.execute(text("""insert into accounting_period_locks(company_id,period_start,period_end)
                values(:company,'2026-01-03','2026-01-03')"""), {"company": self.company})
        with self.session() as db:
            transaction = db.execute(text("select id from account_transactions where source_type='receivable_payment'")).scalar_one()
        with self.assertRaises(HTTPException) as error:
            with self.session() as db:
                self.AccountsService(db).reverse_transaction(str(transaction), str(self.company),
                    TransactionReverseCreate(transaction_date=date(2026, 1, 3)), commit=False)
        self.assertEqual(error.exception.status_code, 422)
        with self.session() as db:
            first = self.AccountsService(db).reverse_transaction(str(transaction), str(self.company),
                TransactionReverseCreate(transaction_date=date(2026, 1, 4)), commit=False)
        with self.session() as db:
            replay = self.AccountsService(db).reverse_transaction(str(transaction), str(self.company),
                TransactionReverseCreate(transaction_date=date(2026, 1, 4)), commit=False)
        self.assertEqual(first["reversal_transaction"]["id"], replay["reversal_transaction"]["id"])

    def test_other_tenant_cannot_collect_this_receivable(self):
        from app.schemas.collections import ReceivablePaymentCreate
        from app.services.collections_service import CollectionsService
        other_owner = uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into tenant_users(id,company_id,email,display_name,password_hash)
                values(:id,:company,:email,'Other owner','test')"""),
                {"id": other_owner, "company": self.other, "email": f"{other_owner}@example.invalid"})
            conn.execute(text("""insert into tenant_memberships(company_id,user_id,role,is_active)
                values(:company,:user,'owner',true)"""), {"company": self.other, "user": other_owner})
        self.collect("10", "tenant-isolation")
        with self.session() as db:
            link = db.execute(text("""select payment_id,transaction_id from sales_collection_gl_links
                where company_id=:company"""), {"company": self.company}).mappings().one()
        with self.session(self.other, other_owner) as db:
            self.assertEqual(db.execute(text("select count(*) from sales_collection_gl_links")).scalar_one(), 0)
            self.assertFalse(db.execute(text("select sales_collection_gl_authorized(:company)"),
                                       {"company": self.company}).scalar_one())
        with self.assertRaises(DBAPIError):
            with self.session(self.other, other_owner) as db:
                db.execute(text("""insert into sales_collection_gl_links(company_id,payment_id,transaction_id)
                   values(:company,:payment,:transaction)"""),
                   {"company": self.company, "payment": link["payment_id"], "transaction": link["transaction_id"]})
        with self.assertRaises(HTTPException) as error:
            with self.session(self.other, other_owner) as db:
                CollectionsService(db).collect_receivable(str(self.receivable_id), str(self.other),
                    ReceivablePaymentCreate(amount=Decimal("10"), account_id=self.bank, payment_mode="bank",
                        payment_date=date(2026, 1, 2), idempotency_key="other-tenant"), commit=False)
        self.assertEqual(error.exception.status_code, 404)
