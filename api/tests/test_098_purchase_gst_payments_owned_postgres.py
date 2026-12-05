"""Test GST purchase payments on a runner-owned disposable PostgreSQL cluster."""
from datetime import date, timedelta
from decimal import Decimal
from concurrent.futures import ThreadPoolExecutor
import os
from threading import Barrier
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

import test_096_purchase_gst_owned_postgres as purchase_support
import test_borrowing_gl_review_postgres as fixture


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the owned PostgreSQL runner")
class TestPurchaseGstPayments(unittest.TestCase):
    revision_target = "098_test_purchase_gst_payments"
    setUpClass = classmethod(purchase_support.TestPurchaseGst.setUpClass.__func__)
    tearDownClass = classmethod(purchase_support.TestPurchaseGst.tearDownClass.__func__)
    setUp = purchase_support.TestPurchaseGst.setUp
    connection = purchase_support.TestPurchaseGst.connection
    insert_session = purchase_support.TestPurchaseGst.insert_session
    bind = purchase_support.TestPurchaseGst.bind
    proof = purchase_support.TestPurchaseGst.proof
    set_proof = purchase_support.TestPurchaseGst.set_proof
    prepare = purchase_support.TestPurchaseGst.prepare
    payload = purchase_support.TestPurchaseGst.payload
    call = purchase_support.TestPurchaseGst.call

    def prepare_payment(self):
        from app.services import cash_gl

        self.prepare()
        bank, bank_gl = uuid4(), uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into accounts(id,company_id,nickname,account_type)
                values(:id,:company,'Bank','bank')"""), {"id": bank, "company": self.company})
            conn.execute(text("""insert into gl_accounts(id,company_id,code,name,account_type)
                values(:id,:company,'BANK','Bank','asset')"""), {"id": bank_gl, "company": self.company})
            conn.execute(text("""insert into test_purchase_gst_payment_allowlist(company_id,reason)
                values(:company,'Disposable payment test')"""), {"company": self.company})
        flags = {"TENALI_CASH_GL_ENABLED": "true", "TENALI_CASH_GL_TEST_COMPANY_IDS": str(self.company),
                 "TENALI_TEST_PURCHASE_GST_PAYMENTS_ENABLED": "true",
                 "TENALI_TEST_PURCHASE_GST_PAYMENT_COMPANY_IDS": str(self.company)}
        flag_patch = patch.dict(os.environ, flags)
        flag_patch.start()
        self.addCleanup(flag_patch.stop)
        with fixture.BorrowingGLReviewPostgresTests.session(self) as db:
            cash_gl.set_mapping(db, self.company, bank, bank_gl)
            cash_gl.activate(db, self.company, "NEW TEST TENANT")
        return bank, bank_gl, self.call(self.payload())["purchase"]["id"]

    def pay(self, purchase, bank, amount, key=None):
        from app.schemas.purchases import PurchasePaymentCreate
        from app.services.purchases_service import PurchasesService

        payload = PurchasePaymentCreate(amount=amount, account_id=bank, payment_mode="bank",
                                        payment_date=date(2026, 1, 2), idempotency_key=key or str(uuid4()))
        with fixture.BorrowingGLReviewPostgresTests.session(self) as db:
            return PurchasesService(db).add_purchase_payment(str(purchase), str(self.company), payload, commit=False)

    def test_partial_and_final_payment_post_to_the_purchase_payable(self):
        bank, bank_gl, purchase = self.prepare_payment()
        for amount, expected in (("40", "PARTIAL"), ("78", "PAID")):
            key = str(uuid4())
            self.assertEqual(self.pay(purchase, bank, amount, key)["payment_status"], expected)
            self.assertEqual(self.pay(purchase, bank, amount, key)["payment_status"], expected)
        with self.engine.connect() as conn:
            lines = conn.execute(text("""select l.account_id,l.debit,l.credit from purchase_payments p
                join test_purchase_gst_payment_links x on x.company_id=p.company_id and x.payment_id=p.id
                join account_transactions t on t.company_id=x.company_id and t.id=x.transaction_id
                join gl_lines l on l.company_id=t.company_id and l.voucher_id=t.cash_gl_voucher_id
                where p.company_id=:company and p.purchase_id=:purchase order by p.amount,l.line_no"""),
                {"company": self.company, "purchase": purchase}).all()
            self.assertEqual(lines, [(self.liability, Decimal("40"), 0), (bank_gl, 0, Decimal("40")),
                                     (self.liability, Decimal("78"), 0), (bank_gl, 0, Decimal("78"))])

    def test_disabled_flags_overpayment_and_paid_cancellation_fail(self):
        from app.services.document_cancellation import Cancellation, cancel_document

        bank, _, purchase = self.prepare_payment()
        with patch.dict(os.environ, {"TENALI_TEST_PURCHASE_GST_PAYMENTS_ENABLED": "false"}):
            with self.assertRaises(HTTPException) as error:
                self.pay(purchase, bank, "1")
            self.assertEqual(error.exception.status_code, 422)
        with patch.dict(os.environ, {"TENALI_TEST_PURCHASE_GST_PAYMENT_COMPANY_IDS": str(self.other)}):
            with self.assertRaises(HTTPException) as error:
                self.pay(purchase, bank, "1")
            self.assertEqual(error.exception.status_code, 403)
        self.pay(purchase, bank, "40")
        with self.assertRaises(HTTPException) as error:
            self.pay(purchase, bank, "79")
        self.assertEqual(error.exception.status_code, 422)
        with fixture.BorrowingGLReviewPostgresTests.session(self) as db:
            for reverse in (False, True):
                with self.assertRaises(HTTPException):
                    cancel_document(db, str(self.company), "purchase", str(purchase),
                                    Cancellation(reason="test", cancellation_date=date(2026, 1, 3),
                                                 reverse_payments=reverse), commit=False)

    def test_direct_sql_cannot_forge_payment_or_rewrite_evidence(self):
        bank, _, purchase = self.prepare_payment()
        self.pay(purchase, bank, "40")
        with self.connection() as conn:
            self.bind(conn)
            params = {"company": self.company, "purchase": purchase, "account": bank}
            statements = (
                "update purchases set amount_paid=42 where company_id=:company and id=:purchase",
                """insert into purchase_payments(company_id,purchase_id,account_id,amount,payment_mode,payment_date,idempotency_key)
                   values(:company,:purchase,:account,10,'bank','2026-01-02','forged-key')""",
                "update purchase_payments set amount=41 where company_id=:company and purchase_id=:purchase",
                "delete from test_purchase_gst_payment_links where company_id=:company",
                "delete from posting_requests where company_id=:company and operation like 'purchase_payment:%'",
            )
            for sql in statements:
                with self.subTest(sql=sql), self.assertRaises(DBAPIError), conn.begin_nested():
                    conn.execute(text(sql), params)
                    conn.execute(text("set constraints all immediate"))

    def test_competing_payments_do_not_overpay(self):
        bank, _, purchase = self.prepare_payment()
        barrier = Barrier(2)
        def worker():
            barrier.wait(timeout=10)
            try:
                self.pay(purchase, bank, "80")
                return "posted"
            except HTTPException as error:
                self.assertEqual(error.status_code, 422)
                return "rejected"
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(lambda _: worker(), range(2)))
        self.assertCountEqual(outcomes, ["posted", "rejected"])
        with self.engine.connect() as conn:
            self.assertEqual(conn.execute(text("""select amount_paid from purchases
                where company_id=:company and id=:purchase"""),
                {"company": self.company, "purchase": purchase}).scalar_one(), Decimal("80"))

    def test_closed_period_blocks_new_payment_but_allows_verified_retry(self):
        bank, _, purchase = self.prepare_payment()
        key = str(uuid4())
        self.pay(purchase, bank, "40", key)
        with self.engine.begin() as conn:
            conn.execute(text("""insert into accounting_period_locks(company_id,period_start,period_end)
                values(:company,'2026-01-01','2026-01-31')"""), {"company": self.company})
        self.assertEqual(self.pay(purchase, bank, "40", key)["amount_paid"], Decimal("40"))
        with self.assertRaises(HTTPException) as error:
            self.pay(purchase, bank, "1")
        self.assertEqual(error.exception.status_code, 422)

    def test_whole_payment_refund_reverses_cash_and_allows_cancellation(self):
        from app.schemas.accounts import TransactionReverseCreate
        from app.schemas.purchases import PurchasePaymentListResponse
        from app.services.accounts_service import AccountsService
        from app.services.document_cancellation import Cancellation, cancel_document
        from app.services.purchases_service import PurchasesService

        bank, bank_gl, purchase = self.prepare_payment()
        self.pay(purchase, bank, "40")
        with self.engine.connect() as conn:
            original = conn.execute(text("""select t.id,t.cash_gl_voucher_id
                from purchase_payments p join test_purchase_gst_payment_links x
                  on x.company_id=p.company_id and x.payment_id=p.id
                join account_transactions t on t.company_id=x.company_id and t.id=x.transaction_id
                where p.company_id=:company and p.purchase_id=:purchase"""),
                {"company": self.company, "purchase": purchase}).one()
        payload = TransactionReverseCreate(transaction_date=date(2026, 1, 3))
        with fixture.BorrowingGLReviewPostgresTests.session(self) as db:
            result = AccountsService(db).reverse_transaction(str(original.id), str(self.company), payload, commit=False)
        with fixture.BorrowingGLReviewPostgresTests.session(self) as db:
            retry = AccountsService(db).reverse_transaction(str(original.id), str(self.company), payload, commit=False)
            self.assertEqual(result["reversal_transaction"]["id"], retry["reversal_transaction"]["id"])
            rows = db.execute(text("""select l.account_id,l.debit,l.credit from account_transactions t
                join gl_lines l on l.company_id=t.company_id and l.voucher_id=t.cash_gl_voucher_id
                where t.company_id=:company and t.id=:id order by l.line_no"""),
                {"company": self.company, "id": result["reversal_transaction"]["id"]}).all()
            self.assertEqual(rows, [(self.liability, 0, Decimal("40")), (bank_gl, Decimal("40"), 0)])
            history = PurchasePaymentListResponse.model_validate(
                PurchasesService(db).list_purchase_payments(str(purchase), str(self.company), page_size=5))
            self.assertEqual(history.items[0].test_gst_transaction_id, original.id)
            self.assertEqual(history.items[0].account_name, "Bank")
            self.assertEqual(history.items[0].reversal_date, date(2026, 1, 3))
            self.assertIsNotNone(history.items[0].reversed_at)
            cancel_document(db, str(self.company), "purchase", str(purchase),
                            Cancellation(reason="Refund received", cancellation_date=date(2026, 1, 3)), commit=False)

    def test_refund_authorization_dates_and_forgery_are_rejected(self):
        from app.schemas.accounts import TransactionReverseCreate
        from app.services.accounts_service import AccountsService
        from app.services.document_cancellation import Cancellation, cancel_document

        bank, _, purchase = self.prepare_payment()
        self.pay(purchase, bank, "40")
        with self.engine.connect() as conn:
            original = conn.execute(text("""select transaction_id from test_purchase_gst_payment_links
                where company_id=:company"""), {"company": self.company}).scalar_one()
            future = conn.execute(text("select current_date")).scalar_one() + timedelta(days=1)

        def reverse(day):
            with fixture.BorrowingGLReviewPostgresTests.session(self) as db:
                return AccountsService(db).reverse_transaction(
                    str(original), str(self.company), TransactionReverseCreate(transaction_date=day), commit=False)

        with patch.dict(os.environ, {"TENALI_TEST_PURCHASE_GST_PAYMENTS_ENABLED": "false"}):
            with self.assertRaises(HTTPException):
                reverse(date(2026, 1, 3))
        with patch.dict(os.environ, {"TENALI_TEST_PURCHASE_GST_PAYMENT_COMPANY_IDS": str(self.other)}):
            with self.assertRaises(HTTPException):
                reverse(date(2026, 1, 3))
        with self.assertRaises(HTTPException):
            reverse(date(2026, 1, 1))
        with self.assertRaises(HTTPException):
            reverse(future)
        with self.connection() as conn:
            self.bind(conn)
            for amount, day in ((39, "2026-01-03"), (40, "2026-01-01"), (40, "2026-01-03")):
                with self.subTest(amount=amount, day=day), self.assertRaises(DBAPIError), conn.begin_nested():
                    conn.execute(text("""insert into account_transactions
                        (company_id,to_account_id,amount,payment_mode,transaction_date,source_type,source_id,reversal_of_transaction_id)
                        values(:company,:bank,:amount,'bank',:day,'reversal',:original,:original)"""),
                        {"company": self.company, "bank": bank, "amount": amount, "day": day, "original": original})
                    conn.execute(text("set constraints all immediate"))
            with self.assertRaises(DBAPIError) as sql_error, conn.begin_nested():
                conn.execute(text("""insert into account_transactions
                    (company_id,to_account_id,amount,payment_mode,transaction_date,source_type,source_id,reversal_of_transaction_id)
                    values(:company,:bank,40,'bank',current_date+1,'reversal',:original,:original)"""),
                    {"company": self.company, "bank": bank, "original": original})
            self.assertIn("actual test GST refund cannot be future dated", str(sql_error.exception))
        with self.engine.begin() as conn:
            conn.execute(text("""insert into accounting_period_locks(company_id,period_start,period_end)
                values(:company,'2026-01-03','2026-01-03')"""), {"company": self.company})
        with self.assertRaises(HTTPException):
            reverse(date(2026, 1, 3))
        reverse(date(2026, 1, 4))
        with self.assertRaises(HTTPException), fixture.BorrowingGLReviewPostgresTests.session(self) as db:
            cancel_document(db, str(self.company), "purchase", str(purchase),
                            Cancellation(reason="Refund received", cancellation_date=date(2026, 1, 2)), commit=False)

    def test_concurrent_refund_retries_return_one_reversal(self):
        from app.schemas.accounts import TransactionReverseCreate
        from app.services.accounts_service import AccountsService

        bank, _, purchase = self.prepare_payment()
        self.pay(purchase, bank, "40")
        with self.engine.connect() as conn:
            original = conn.execute(text("""select transaction_id from test_purchase_gst_payment_links
                where company_id=:company"""), {"company": self.company}).scalar_one()
        barrier = Barrier(2)
        def worker():
            barrier.wait(timeout=10)
            with fixture.BorrowingGLReviewPostgresTests.session(self) as db:
                result = AccountsService(db).reverse_transaction(
                    str(original), str(self.company), TransactionReverseCreate(transaction_date=date(2026, 1, 3)),
                    commit=False)
                return result["reversal_transaction"]["id"]
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(lambda _: worker(), range(2)))
        self.assertEqual(outcomes[0], outcomes[1])

    def test_tenant_payment_links_are_isolated(self):
        tenants = [self]
        bank, _, purchase = self.prepare_payment()
        self.pay(purchase, bank, "10")
        for _ in range(2):
            tenant = type(self)("runTest")
            tenant.setUp()
            self.addCleanup(tenant.doCleanups)
            other_bank, _, other_purchase = tenant.prepare_payment()
            tenant.pay(other_purchase, other_bank, "10")
            tenants.append(tenant)
        for tenant in tenants:
            with fixture.BorrowingGLReviewPostgresTests.session(tenant) as db:
                self.assertEqual(db.execute(text("select count(*) from test_purchase_gst_payment_links")).scalar_one(), 1)
                if tenant is not self:
                    self.assertIsNone(db.execute(text("""select id from purchases
                        where company_id=:company and id=:purchase"""),
                        {"company": tenant.company, "purchase": purchase}).scalar_one_or_none())


class TestPurchaseGstPreviousPaths(purchase_support.TestPurchaseGst):
    revision_target = "098_test_purchase_gst_payments"

    def test_three_tenant_postings_and_cancellations_are_isolated(self):
        with patch.object(purchase_support, "TestPurchaseGst", type(self)):
            super().test_three_tenant_postings_and_cancellations_are_isolated()


class TestGstCollectionsPreviousPaths(purchase_support.collections_support.TestGstCollections):
    revision_target = "098_test_purchase_gst_payments"
