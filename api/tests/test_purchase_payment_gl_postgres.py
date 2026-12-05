"""Restricted service-purchase payment tests on a disposable PostgreSQL cluster."""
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
class PurchasePaymentGLPostgresTests(unittest.TestCase):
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
            command.upgrade(cfg, "084_purchase_gl_payments")
        except BaseException:
            support.MixedGLPostgresTests.tearDownClass.__func__(cls)
            raise

    @classmethod
    def tearDownClass(cls):
        support.MixedGLPostgresTests.tearDownClass.__func__(cls)

    def setUp(self):
        support.MixedGLPostgresTests.setUp(self)
        self.payable, self.expense = uuid4(), uuid4()
        flags = patch.dict(os.environ, {"TENALI_PURCHASE_GL_ENABLED": "true",
            "TENALI_PURCHASE_GST_REVIEW_ENABLED": "", "TENALI_PURCHASE_PAYMENT_GL_ENABLED": "true",
            "TENALI_PURCHASE_PAYMENT_GL_TEST_COMPANY_IDS": str(self.company)})
        flags.start()
        self.addCleanup(flags.stop)
        with self.engine.begin() as conn:
            self.store = conn.execute(text("select id from stores where company_id=:company"),
                                      {"company": self.company}).scalar_one()
            conn.execute(text("""insert into gl_accounts(id,company_id,code,name,account_type)
                values(:ap,:company,'AP','Payable','liability'),(:expense,:company,'EXP','Expense','expense')"""),
                {"ap": self.payable, "expense": self.expense, "company": self.company})
            conn.execute(text("""insert into purchase_gl_policies
                (company_id,payable_account_id,expense_account_id,reviewed_by,active)
                values(:company,:ap,:expense,:owner,true)"""),
                {"company": self.company, "ap": self.payable, "expense": self.expense, "owner": self.owner})
            conn.execute(text("""insert into hsn_masters(company_id,code,description,gst_rate)
                values(:company,'9983','Service',0)"""), {"company": self.company})
            conn.execute(text("""insert into purchase_payment_gl_test_allowlist(company_id,reason)
                values(:company,'Disposable payment test')"""), {"company": self.company})
        from app.schemas.purchases import PurchaseCreate
        from app.services.purchases_service import PurchasesService
        with self.session() as db:
            purchase = PurchasesService(db).create_purchase(str(self.company), PurchaseCreate(bill_number="SUP-PPGP-67",
                vendor_party_id=self.party, store_id=self.store, purchase_date=date(2026, 1, 1),
                receipt_type="SERVICE", purchase_gl_service_attestation=True, idempotency_key=str(uuid4()),
                lines=[{"description": "Consulting", "hsn": "9983", "quantity": "1", "rate": "100"}]),
                commit=False)
        self.purchase_id = purchase["id"]

    def pay(self, amount, key):
        from app.schemas.purchases import PurchasePaymentCreate
        from app.services.purchases_service import PurchasesService
        with self.session() as db:
            return PurchasesService(db).add_purchase_payment(str(self.purchase_id), str(self.company),
                PurchasePaymentCreate(amount=Decimal(amount), account_id=self.bank, payment_mode="bank",
                    payment_date=date(2026, 1, 2), idempotency_key=key), commit=False)

    def test_partial_full_retry_and_exact_reversal(self):
        from app.schemas.accounts import TransactionReverseCreate
        self.pay("30", "payment-one")
        self.assertEqual(Decimal(str(self.pay("30", "payment-one")["amount_paid"])), Decimal("30"))
        self.pay("70", "payment-two")
        with self.session() as db:
            rows = db.execute(text("""select t.id,l.account_id,l.debit,l.credit from purchase_payments p
                join account_transactions t on t.company_id=p.company_id and t.source_id=p.id
                  and t.source_type='purchase_payment'
                join gl_lines l on l.company_id=t.company_id and l.voucher_id=t.cash_gl_voucher_id
                where p.company_id=:company and p.idempotency_key='payment-one' order by l.line_no"""),
                {"company": self.company}).all()
            self.assertEqual([(r.account_id, r.debit, r.credit) for r in rows],
                             [(self.payable, Decimal("30"), 0), (self.cash_ledger, 0, Decimal("30"))])
            reversal = self.AccountsService(db).reverse_transaction(str(rows[0].id), str(self.company),
                TransactionReverseCreate(transaction_date=date(2026, 1, 3)), commit=False)
        with self.session() as db:
            lines = db.execute(text("""select l.account_id,l.debit,l.credit from account_transactions t
                join gl_lines l on l.company_id=t.company_id and l.voucher_id=t.cash_gl_voucher_id
                where t.id=:id order by l.line_no"""), {"id": reversal["reversal_transaction"]["id"]}).all()
            self.assertEqual(lines, [(self.payable, 0, Decimal("30")), (self.cash_ledger, Decimal("30"), 0)])
            self.assertEqual(db.execute(text("select amount_paid from purchases where id=:id"),
                                        {"id": self.purchase_id}).scalar_one(), Decimal("70"))
        with self.assertRaises(HTTPException) as error:
            self.pay("30", "payment-one")
        self.assertEqual(error.exception.status_code, 409)

    def test_concurrent_retries_and_overpayment_cap(self):
        gate = Barrier(2, timeout=15)
        def submit(key):
            gate.wait()
            try:
                self.pay("60", key)
                return 201
            except HTTPException as error:
                return error.status_code
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted(pool.map(submit, ("same-key", "same-key"))), [201, 201])
        gate = Barrier(2, timeout=15)
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted(pool.map(submit, ("key-one", "key-two"))), [422, 422])
        with self.assertRaises(HTTPException) as error:
            self.pay("61", "same-key")
        self.assertEqual(error.exception.status_code, 409)

    def test_concurrent_distinct_payments_cannot_exceed_purchase(self):
        gate = Barrier(2, timeout=15)
        def submit(key):
            gate.wait()
            try:
                self.pay("60", key)
                return 201
            except HTTPException as error:
                return error.status_code
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted(pool.map(submit, ("first", "second"))), [201, 422])
        with self.session() as db:
            self.assertEqual(db.execute(text("select amount_paid from purchases where id=:id"),
                                        {"id": self.purchase_id}).scalar_one(), Decimal("60"))

    def test_disabled_or_unallowlisted_payments_are_rejected(self):
        for flags, status in (
            ({"TENALI_PURCHASE_PAYMENT_GL_ENABLED": "false"}, 422),
            ({"TENALI_PURCHASE_GL_ENABLED": "false"}, 422),
            ({"TENALI_CASH_GL_ENABLED": "false"}, 422),
            ({"TENALI_GENERAL_LEDGER_ENABLED": "false"}, 422),
            ({"TENALI_PURCHASE_PAYMENT_GL_TEST_COMPANY_IDS": ""}, 403),
        ):
            with self.subTest(flags=flags), patch.dict(os.environ, flags):
                with self.assertRaises(HTTPException) as error:
                    self.pay("20", "disabled")
                self.assertEqual(error.exception.status_code, status)
        with self.engine.begin() as conn:
            conn.execute(text("delete from purchase_payment_gl_test_allowlist where company_id=:company"),
                         {"company": self.company})
        with self.assertRaises(HTTPException) as error:
            self.pay("20", "not-allowed")
        self.assertEqual(error.exception.status_code, 403)

    def test_flag_shutdown_cannot_reverse_without_ledger(self):
        from app.schemas.accounts import TransactionReverseCreate

        self.pay("20", "before-shutdown")
        with self.session() as db:
            transaction = db.execute(text("""select id from account_transactions
                where company_id=:company and source_type='purchase_payment'"""),
                {"company": self.company}).scalar_one()
        for flag in ("TENALI_PURCHASE_PAYMENT_GL_ENABLED", "TENALI_PURCHASE_GL_ENABLED",
                     "TENALI_CASH_GL_ENABLED", "TENALI_GENERAL_LEDGER_ENABLED"):
            with self.subTest(flag=flag), patch.dict(os.environ, {flag: "false"}):
                with self.assertRaises(HTTPException):
                    with self.session() as db:
                        self.AccountsService(db).reverse_transaction(str(transaction), str(self.company),
                            TransactionReverseCreate(transaction_date=date(2026, 1, 3)), commit=False)
        with self.session() as db:
            self.assertEqual(db.execute(text("select amount_paid from purchases where id=:id"),
                                        {"id": self.purchase_id}).scalar_one(), Decimal("20"))
            self.assertEqual(db.execute(text("""select count(*) from account_transactions
                where company_id=:company and reversal_of_transaction_id=:transaction"""),
                {"company": self.company, "transaction": transaction}).scalar_one(), 0)

    def test_closed_period_and_failed_post_are_atomic(self):
        from app.schemas.purchases import PurchasePaymentCreate
        from app.services.purchases_service import PurchasesService
        with self.engine.begin() as conn:
            conn.execute(text("""insert into accounting_period_locks(company_id,period_start,period_end)
                values(:company,'2026-01-02','2026-01-02')"""), {"company": self.company})
        with self.assertRaises(HTTPException):
            self.pay("20", "closed")
        with patch("app.services.purchases_service.finish_posting", side_effect=RuntimeError("test rollback")):
            with self.assertRaisesRegex(RuntimeError, "test rollback"):
                with self.session() as db:
                    PurchasesService(db).add_purchase_payment(str(self.purchase_id), str(self.company),
                        PurchasePaymentCreate(amount=Decimal("20"), account_id=self.bank, payment_mode="bank",
                            payment_date=date(2026, 1, 3), idempotency_key="rollback"), commit=False)
        with self.session() as db:
            self.assertEqual(db.execute(text("select count(*) from purchase_payments")).scalar_one(), 0)
            self.assertEqual(db.execute(text("select count(*) from account_transactions")).scalar_one(), 0)
            self.assertEqual(db.execute(text("select amount_paid from purchases where id=:id"),
                                        {"id": self.purchase_id}).scalar_one(), 0)

    def test_payment_waits_for_period_close_and_then_rejects(self):
        from app.services.general_ledger import lock_ledger_period

        started = Event()
        with self.session() as closing:
            lock_ledger_period(closing, str(self.company))
            closing.execute(text("""insert into accounting_period_locks(company_id,period_start,period_end)
                values(:company,'2026-01-02','2026-01-02')"""), {"company": self.company})
            def post():
                started.set()
                return self.pay("20", "close-race")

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
            self.assertEqual(db.execute(text("select count(*) from purchase_payments")).scalar_one(), 0)
            self.assertEqual(db.execute(text("select count(*) from account_transactions")).scalar_one(), 0)
            self.assertEqual(db.execute(text("select amount_paid from purchases where id=:id"),
                                        {"id": self.purchase_id}).scalar_one(), 0)

    def test_period_close_waits_for_payment_to_commit(self):
        from app.schemas.accounts import PeriodLockCreate
        from app.schemas.purchases import PurchasePaymentCreate
        from app.services.purchases_service import PurchasesService

        started = Event()
        with self.session() as posting:
            PurchasesService(posting).add_purchase_payment(str(self.purchase_id), str(self.company),
                PurchasePaymentCreate(amount=Decimal("20"), account_id=self.bank, payment_mode="bank",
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
            self.assertEqual(db.execute(text("select amount_paid from purchases where id=:id"),
                                        {"id": self.purchase_id}).scalar_one(), Decimal("20"))
            self.assertEqual(db.execute(text("select count(*) from purchase_payments")).scalar_one(), 1)

    def test_direct_sql_cannot_forge_payment_or_retry_history(self):
        with self.assertRaises(DBAPIError):
            with self.session() as db:
                db.execute(text("""insert into purchase_payments
                    (company_id,purchase_id,account_id,amount,payment_mode,payment_date,idempotency_key)
                    values(:company,:purchase,:account,10,'bank','2026-01-02','forged')"""),
                    {"company": self.company, "purchase": self.purchase_id, "account": self.bank})
        self.pay("20", "immutable")
        with self.assertRaises(DBAPIError):
            with self.session() as db:
                db.execute(text("""update posting_requests set payload_hash='tampered'
                    where company_id=:company and request_key='immutable'"""), {"company": self.company})
        with self.assertRaises(DBAPIError):
            with self.session() as db:
                db.execute(text("update purchases set amount_paid=21 where id=:id"), {"id": self.purchase_id})
        self.assertEqual(Decimal(str(self.pay("20", "immutable")["amount_paid"])), Decimal("20"))

    def test_duplicate_cash_movement_for_one_payment_is_rejected(self):
        self.pay("20", "duplicate-guard")
        with self.assertRaises(DBAPIError):
            with self.session() as db:
                original = db.execute(text("""select * from account_transactions where company_id=:company
                    and source_type='purchase_payment'"""), {"company": self.company}).mappings().one()
                duplicate = db.execute(text("""insert into account_transactions
                    (company_id,from_account_id,amount,payment_mode,transaction_date,source_type,source_id,description)
                    values(:company,:account,:amount,:mode,:day,'purchase_payment',:source,'duplicate')
                    returning id,from_account_id,to_account_id,amount,transaction_date,description"""),
                    {"company": self.company, "account": original["from_account_id"], "amount": original["amount"],
                     "mode": original["payment_mode"], "day": original["transaction_date"],
                     "source": original["source_id"]}).mappings().one()
                self.cash_gl.post(db, self.company, duplicate, self.payable)

    def test_repeatable_read_cannot_bypass_payment_fence(self):
        with self.assertRaises(DBAPIError):
            with self.engine.connect().execution_options(isolation_level="REPEATABLE READ") as conn:
                with conn.begin():
                    conn.execute(text("set local role tenali_runtime"))
                    conn.execute(text("""select set_config('app.tenant_id',:company,true),
                        set_config('app.actor_user_id',:actor,true)"""),
                        {"company": str(self.company), "actor": str(self.owner)})
                    conn.execute(text("""insert into purchase_payments
                        (company_id,purchase_id,account_id,amount,payment_mode,payment_date,idempotency_key)
                        values(:company,:purchase,:account,10,'bank','2026-01-02','stale')"""),
                        {"company": self.company, "purchase": self.purchase_id, "account": self.bank})

    def test_wrong_payable_ledger_is_rejected_at_commit(self):
        from app.services.posting_service import finish_posting
        with self.assertRaisesRegex(DBAPIError, "Purchase payment requires its exact source"):
            with self.session() as db:
                payment = db.execute(text("""insert into purchase_payments
                    (company_id,purchase_id,account_id,amount,payment_mode,payment_date,idempotency_key)
                    values(:company,:purchase,:account,10,'bank','2026-01-02','wrong-ledger') returning id"""),
                    {"company": self.company, "purchase": self.purchase_id, "account": self.bank}).mappings().one()
                transaction = db.execute(text("""insert into account_transactions
                    (company_id,from_account_id,amount,payment_mode,transaction_date,source_type,source_id,description)
                    values(:company,:account,10,'bank','2026-01-02','purchase_payment',:payment,'payment')
                    returning id,from_account_id,to_account_id,amount,transaction_date,description"""),
                    {"company": self.company, "account": self.bank, "payment": payment["id"]}).mappings().one()
                self.cash_gl.post(db, self.company, transaction, self.expense)
                db.execute(text("""insert into purchase_payment_gl_links(company_id,payment_id,transaction_id)
                    values(:company,:payment,:transaction)"""),
                    {"company": self.company, "payment": payment["id"], "transaction": transaction["id"]})
                db.execute(text("""update purchases set amount_paid=10,payment_status='PARTIAL' where id=:id"""),
                           {"id": self.purchase_id})
                from app.schemas.purchases import PurchasePaymentCreate
                finish_posting(db, str(self.company), f"purchase_payment:{self.purchase_id}",
                    PurchasePaymentCreate(amount=Decimal("10"), account_id=self.bank, payment_mode="bank",
                        payment_date=date(2026, 1, 2), idempotency_key="wrong-ledger"),
                    {"payment_id": payment["id"], "purchase": {"id": self.purchase_id}})

    def test_payment_cash_mode_and_reference_must_match_at_commit(self):
        from app.schemas.purchases import PurchasePaymentCreate
        from app.services.purchases_service import PurchasesService

        for field, value, reference in (("payment_mode", "cash", "original"),
                                        ("reference", "different", "original"),
                                        ("reference", None, "original"),
                                        ("reference", "different", None)):
            with self.subTest(field=field, value=value, reference=reference):
                def mismatch(conn, cursor, statement, parameters, context, executemany):
                    if "insert into account_transactions" in statement.lower():
                        parameters = dict(parameters, **{field: value})
                    return statement, parameters

                with self.assertRaisesRegex(DBAPIError, "Purchase payment requires its exact source"):
                    with self.session() as db:
                        event.listen(db.connection(), "before_cursor_execute", mismatch, retval=True)
                        PurchasesService(db).add_purchase_payment(str(self.purchase_id), str(self.company),
                            PurchasePaymentCreate(amount=Decimal("10"), account_id=self.bank,
                                payment_mode="bank", reference=reference, payment_date=date(2026, 1, 2),
                                idempotency_key=f"mismatch-{field}"), commit=False)
        self.pay("10", "valid-after-mismatch")

    def test_cancel_only_after_reversal_and_reversal_retry(self):
        from app.schemas.accounts import TransactionReverseCreate
        from app.services.document_cancellation import Cancellation, cancel_document
        self.pay("20", "cancel-test")
        with self.assertRaises(HTTPException):
            with self.session() as db:
                cancel_document(db, str(self.company), "purchase", str(self.purchase_id),
                    Cancellation(reason="Void", cancellation_date=date(2026, 1, 4)), commit=False)
        with self.engine.begin() as conn:
            conn.execute(text("""insert into accounting_period_locks(company_id,period_start,period_end)
                values(:company,'2026-01-03','2026-01-03')"""), {"company": self.company})
        with self.session() as db:
            transaction = db.execute(text("select id from account_transactions where source_type='purchase_payment'")).scalar_one()
        with self.assertRaises(HTTPException):
            with self.session() as db:
                self.AccountsService(db).reverse_transaction(str(transaction), str(self.company),
                    TransactionReverseCreate(transaction_date=date(2026, 1, 3)), commit=False)
        with self.session() as db:
            first = self.AccountsService(db).reverse_transaction(str(transaction), str(self.company),
                TransactionReverseCreate(transaction_date=date(2026, 1, 4)), commit=False)
        with self.session() as db:
            again = self.AccountsService(db).reverse_transaction(str(transaction), str(self.company),
                TransactionReverseCreate(transaction_date=date(2026, 1, 4)), commit=False)
            self.assertEqual(first["reversal_transaction"]["id"], again["reversal_transaction"]["id"])
        with self.assertRaises(HTTPException) as error:
            with self.session() as db:
                cancel_document(db, str(self.company), "purchase", str(self.purchase_id),
                    Cancellation(reason="Void", cancellation_date=date(2026, 1, 2)), commit=False)
        self.assertEqual(error.exception.status_code, 422)
        from app.schemas.general_ledger import VoucherReversal
        from app.services import general_ledger
        with self.assertRaises(DBAPIError):
            with self.session() as db:
                voucher = db.execute(text("select purchase_gl_voucher_id from purchases where id=:id"),
                                     {"id": self.purchase_id}).scalar_one()
                general_ledger.reverse_voucher(db, self.company, voucher, VoucherReversal(
                    voucher_date=date(2026, 1, 2), description="Premature cancellation",
                    source_type="purchase_service_cancellation", source_id=str(self.purchase_id)))
                db.execute(text("""update purchases set status='CANCELLED',cancelled_at='2026-01-02',
                    cancellation_reason='Void' where id=:id"""), {"id": self.purchase_id})
        with self.session() as db:
            result = cancel_document(db, str(self.company), "purchase", str(self.purchase_id),
                Cancellation(reason="Void", cancellation_date=date(2026, 1, 4)), commit=False)
            self.assertEqual(result["status"], "CANCELLED")

    def test_other_tenant_cannot_pay_this_purchase(self):
        from app.schemas.purchases import PurchasePaymentCreate
        from app.services.purchases_service import PurchasesService
        other_owner = uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into tenant_users(id,company_id,email,display_name,password_hash)
                values(:id,:company,:email,'Other owner','test')"""),
                {"id": other_owner, "company": self.other, "email": f"{other_owner}@example.invalid"})
            conn.execute(text("""insert into tenant_memberships(company_id,user_id,role,is_active)
                values(:company,:user,'owner',true)"""), {"company": self.other, "user": other_owner})
        self.pay("10", "tenant-isolation")
        with self.session() as db:
            link = db.execute(text("""select payment_id,transaction_id from purchase_payment_gl_links
                where company_id=:company"""), {"company": self.company}).mappings().one()
        with self.session(self.other, other_owner) as db:
            self.assertEqual(db.execute(text("select count(*) from purchase_payment_gl_links")).scalar_one(), 0)
            self.assertFalse(db.execute(text("select purchase_payment_gl_authorized(:company)"),
                                       {"company": self.company}).scalar_one())
        with self.assertRaises(DBAPIError):
            with self.session(self.other, other_owner) as db:
                db.execute(text("""insert into purchase_payment_gl_links(company_id,payment_id,transaction_id)
                   values(:company,:payment,:transaction)"""),
                   {"company": self.company, "payment": link["payment_id"], "transaction": link["transaction_id"]})
        with self.assertRaises(HTTPException) as error:
            with self.session(self.other, other_owner) as db:
                PurchasesService(db).add_purchase_payment(str(self.purchase_id), str(self.other),
                    PurchasePaymentCreate(amount=Decimal("10"), account_id=self.bank, payment_mode="bank",
                        payment_date=date(2026, 1, 2), idempotency_key="other-tenant"), commit=False)
        self.assertEqual(error.exception.status_code, 404)

    def test_collection_and_vendor_payment_reconcile_in_financial_reports(self):
        from app.schemas.accounts import TransactionReverseCreate
        from app.schemas.billing import InvoiceCreate, InvoiceLineCreate
        from app.schemas.collections import ReceivablePaymentCreate
        from app.services import general_ledger
        from app.services.billing_service import BillingService
        from app.services.collections_service import CollectionsService
        ar, income = uuid4(), uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("update companies set gst_registered=false,address='Seller address' where id=:company"),
                         {"company": self.company})
            conn.execute(text("""insert into gl_accounts(id,company_id,code,name,account_type)
                values(:ar,:company,'AR','Receivable','asset'),(:income,:company,'REV','Revenue','income')"""),
                {"ar": ar, "income": income, "company": self.company})
            conn.execute(text("""insert into sales_gl_policies
                (company_id,receivable_account_id,revenue_account_id,reviewed_by,service_only,zero_tax_only,active)
                values(:company,:ar,:income,:owner,true,true,true)"""),
                {"company": self.company, "ar": ar, "income": income, "owner": self.owner})
            conn.execute(text("""insert into sales_collection_gl_test_allowlist(company_id,reason)
                values(:company,'Disposable mixed test')"""), {"company": self.company})
        flags = {"TENALI_SALES_GL_ENABLED": "true", "TENALI_SALES_COLLECTION_GL_ENABLED": "true",
                 "TENALI_SALES_COLLECTION_GL_TEST_COMPANY_IDS": str(self.company)}
        with patch.dict(os.environ, flags):
            with self.session() as db:
                invoice = BillingService(db).create_invoice(str(self.company), InvoiceCreate(
                    customer_party_id=self.party, store_id=self.store, invoice_date=date(2026, 1, 1),
                    idempotency_key=str(uuid4()), sales_gl_service_attestation=True,
                    billing_address="Customer address", place_of_supply="29 - Karnataka",
                    lines=[InvoiceLineCreate(description="Consulting", quantity=1, rate=Decimal("150"))]), commit=False)
            with self.session() as db:
                receivable = db.execute(text("select id from receivables where invoice_id=:invoice"),
                                        {"invoice": invoice["id"]}).scalar_one()
                CollectionsService(db).collect_receivable(str(receivable), str(self.company),
                    ReceivablePaymentCreate(amount=Decimal("70"), account_id=self.bank, payment_mode="bank",
                        payment_date=date(2026, 1, 2), idempotency_key="mixed-collection"), commit=False)
            self.pay("30", "mixed-payment")
        with self.session() as db:
            trial = general_ledger.trial_balance(db, self.company, date(2026, 1, 2))
            self.assertEqual((trial["debit_total"], trial["credit_total"]), (Decimal("220"), Decimal("220")))
            sheet = general_ledger.balance_sheet(db, self.company, date(2026, 1, 2))
            self.assertEqual((sheet["asset_total"], sheet["liability_total"], sheet["unclosed_earnings"],
                              sheet["liabilities_and_equity"]),
                             (Decimal("120"), Decimal("70"), Decimal("50"), Decimal("120")))
            profit = general_ledger.profit_and_loss(db, self.company, date(2026, 1, 1), date(2026, 1, 2))
            self.assertEqual((profit["income_total"], profit["expense_total"], profit["net_income"]),
                             (Decimal("150"), Decimal("100"), Decimal("50")))
            transactions = dict(db.execute(text("""select source_type,id from account_transactions
                where company_id=:company and source_type in ('receivable_payment','purchase_payment')"""),
                {"company": self.company}).all())
        with patch.dict(os.environ, flags):
            for source, day in (("receivable_payment", date(2026, 4, 1)),
                                ("purchase_payment", date(2026, 7, 1))):
                with self.session() as db:
                    self.AccountsService(db).reverse_transaction(str(transactions[source]), str(self.company),
                        TransactionReverseCreate(transaction_date=day), commit=False)
        with self.session() as db:
            for day, gross, net, assets, liabilities in (
                (date(2026, 1, 1), "250", "250", "150", "100"),
                (date(2026, 1, 2), "350", "220", "120", "70"),
                (date(2026, 3, 31), "350", "220", "120", "70"),
                (date(2026, 6, 30), "420", "250", "120", "70"),
                (date(2026, 9, 30), "450", "250", "150", "100"),
                (date(2027, 3, 31), "450", "250", "150", "100"),
            ):
                with self.subTest(day=day):
                    trial = general_ledger.trial_balance(db, self.company, day)
                    sheet = general_ledger.balance_sheet(db, self.company, day)
                    self.assertEqual(sum(row["debit"] for row in trial["items"]), Decimal(gross))
                    self.assertEqual(sum(row["credit"] for row in trial["items"]), Decimal(gross))
                    self.assertEqual((trial["debit_total"], trial["credit_total"]), (Decimal(net), Decimal(net)))
                    self.assertEqual((sheet["asset_total"], sheet["liability_total"], sheet["unclosed_earnings"],
                                      sheet["liabilities_and_equity"]),
                                     (Decimal(assets), Decimal(liabilities), Decimal("50"), Decimal(assets)))
            for start, end, income, expense in (
                (date(2026, 1, 1), date(2026, 1, 1), "150", "100"),
                (date(2026, 1, 1), date(2026, 1, 7), "150", "100"),
                (date(2026, 1, 1), date(2026, 1, 31), "150", "100"),
                (date(2026, 1, 1), date(2026, 3, 31), "150", "100"),
                (date(2026, 1, 1), date(2026, 6, 30), "150", "100"),
                (date(2026, 1, 1), date(2026, 12, 31), "150", "100"),
                (date(2026, 4, 1), date(2027, 3, 31), "0", "0"),
            ):
                with self.subTest(start=start, end=end):
                    profit = general_ledger.profit_and_loss(db, self.company, start, end)
                    self.assertEqual((profit["income_total"], profit["expense_total"], profit["net_income"]),
                                     (Decimal(income), Decimal(expense), Decimal(income) - Decimal(expense)))
