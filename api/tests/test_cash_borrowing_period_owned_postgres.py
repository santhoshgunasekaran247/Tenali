"""Legacy cash and borrowing writes versus period close on an owned cluster."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from decimal import Decimal
import os
from queue import Queue
from threading import Barrier, Event
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import event, text
from sqlalchemy.orm import Session

import test_borrowing_gl_review_postgres as support


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the isolated PostgreSQL runner")
class CashBorrowingPeriodTests(unittest.TestCase):
    revision_target = "085_inventory_runtime_fence"
    session = support.BorrowingGLReviewPostgresTests.session
    day = date(2026, 1, 2)

    @classmethod
    def setUpClass(cls):
        support.BorrowingGLReviewPostgresTests.setUpClass.__func__(cls)

    @classmethod
    def tearDownClass(cls):
        support.BorrowingGLReviewPostgresTests.tearDownClass.__func__(cls)

    def setUp(self):
        flags = patch.dict(os.environ, {"TENALI_GENERAL_LEDGER_ENABLED": "", "TENALI_CASH_GL_ENABLED": "",
                                        "TENALI_BORROWING_GL_ENABLED": "", "TENALI_SALES_GL_ENABLED": "",
                                        "TENALI_PURCHASE_GL_ENABLED": ""})
        flags.start()
        self.addCleanup(flags.stop)

    def setup_tenant(self, kind=None):
        support.BorrowingGLReviewPostgresTests.setUp(self)
        self.bank, self.original, self.purchase = uuid4(), uuid4(), uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into accounts(id,company_id,nickname,account_type)
                values(:id,:company,'Bank','bank')"""), {"id": self.bank, "company": self.company})
            conn.execute(text("""insert into account_transactions
                (id,company_id,to_account_id,amount,transaction_date)
                values(:id,:company,:bank,10,:day)"""),
                {"id": self.original, "company": self.company, "bank": self.bank, "day": self.day})
            conn.execute(text("""insert into purchases
                (id,company_id,vendor_party_id,purchase_date,subtotal,total,receipt_type)
                values(:id,:company,:party,:day,10,10,'SERVICE')"""),
                {"id": self.purchase, "company": self.company, "party": self.party, "day": self.day})
            if kind == "refund":
                self.refund, reversal, invoice = uuid4(), uuid4(), uuid4()
                conn.execute(text("""insert into invoices
                    (id,company_id,invoice_number,customer_party_id,status)
                    values(:id,:company,:number,:party,'CANCELLED')"""),
                    {"id": invoice, "company": self.company, "number": str(invoice), "party": self.party})
                conn.execute(text("""update account_transactions set source_type='invoice',source_id=:invoice
                    where id=:original"""), {"invoice": invoice, "original": self.original})
                conn.execute(text("""insert into account_transactions
                    (id,company_id,from_account_id,amount,transaction_date,reversal_of_transaction_id)
                    values(:id,:company,:bank,10,:day,:original)"""),
                    {"id": reversal, "company": self.company, "bank": self.bank,
                     "day": self.day, "original": self.original})
                conn.execute(text("""insert into refund_settlements
                    (id,company_id,direction,document_type,document_id,party_id,
                     original_transaction_id,reversal_transaction_id,amount)
                    values(:id,:company,'PAY_CUSTOMER','invoice',:document,:party,:original,:reversal,10)"""),
                    {"id": self.refund, "company": self.company, "document": invoice, "party": self.party,
                     "original": self.original, "reversal": reversal})
        if kind == "delete":
            from app.services.transaction_deletion import TransactionDeletionService
            with self.session() as db:
                self.deletion_preview = TransactionDeletionService(db, str(self.company)).preview(
                    "account_transaction", str(self.original))

    def write(self, db, kind):
        from app.schemas.accounts import AccountTransactionCreate, BusinessPaymentCreate, TransactionReverseCreate
        from app.schemas.settlements import BorrowingEntryCreate
        from app.services.accounts_service import AccountsService
        from app.services.settlements_service import SettlementsService
        accounts = AccountsService(db)
        if kind == "manual":
            return accounts.create_transaction(str(self.company), AccountTransactionCreate(
                to_account_id=self.bank, amount=Decimal("10"), transaction_date=self.day), commit=False)
        if kind == "business":
            return accounts.create_business_payment(str(self.company), BusinessPaymentCreate(
                from_account_id=self.bank, amount=Decimal("10"), purpose="expense", create_borrowing=False,
                transaction_date=self.day, idempotency_key="period-business-payment"), commit=False)
        if kind == "reverse":
            return accounts.reverse_transaction(str(self.original), str(self.company),
                TransactionReverseCreate(transaction_date=self.day), commit=False)
        if kind == "cancel":
            from app.services.document_cancellation import Cancellation, cancel_document
            return cancel_document(db, str(self.company), "purchase", str(self.purchase),
                Cancellation(reason="Period close test", cancellation_date=self.day), commit=False)
        if kind == "invoice":
            from app.schemas.billing import InvoiceCreate
            from app.services.billing_service import BillingService
            return BillingService(db).create_invoice(str(self.company), InvoiceCreate(
                customer_party_id=self.party, invoice_date=self.day, subtotal=Decimal("10"),
                idempotency_key="period-invoice-create"), commit=False)
        if kind == "purchase":
            from app.schemas.purchases import PurchaseCreate
            from app.services.purchases_service import PurchasesService
            return PurchasesService(db).create_purchase(str(self.company), PurchaseCreate(bill_number="SUP-CBPOP-109",
                vendor_party_id=self.party, purchase_date=self.day, subtotal=Decimal("10"),
                receipt_type="SERVICE", idempotency_key="period-purchase-create"), commit=False)
        if kind == "refund":
            from app.services.refund_settlements import RefundSettle, RefundSettlementsService
            return RefundSettlementsService(db).settle(str(self.refund),
                RefundSettle(account_id=str(self.bank), settled_on=self.day), commit=False)
        if kind == "delete":
            from app.services.transaction_deletion import TransactionDeletionService
            return TransactionDeletionService(db, str(self.company)).delete(
                "account_transaction", str(self.original), self.deletion_preview["token"],
                self.deletion_preview["confirm_text"], "Testing reviewed deletion", commit=False)
        return SettlementsService(db).create_borrowing(str(self.company), BorrowingEntryCreate(
            party_id=self.party, direction="borrow", amount=Decimal("10"),
            transaction_date=self.day, create_account_transaction=False), commit=False)

    def close(self, db):
        from app.schemas.accounts import PeriodLockCreate
        from app.services.accounts_service import AccountsService
        return AccountsService(db).close_period(str(self.company),
            PeriodLockCreate(period_start=self.day, period_end=self.day))

    def wait_blocked(self, pid, blocker):
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            with self.engine.connect() as observer:
                if blocker in observer.execute(text("select pg_blocking_pids(:pid)"), {"pid": pid}).scalar_one():
                    return
            time.sleep(0.02)
        self.fail("Expected writer or period close to wait for the other transaction")

    def test_close_waits_for_each_legacy_writer(self):
        for kind in ("manual", "business", "reverse", "borrow", "cancel", "invoice", "purchase", "refund", "delete"):
            with self.subTest(kind=kind):
                self.setup_tenant(kind)
                ready = Queue()
                def close():
                    with self.session() as db:
                        ready.put(db.execute(text("select pg_backend_pid()")).scalar_one())
                        self.close(db)
                with self.session() as writer:
                    self.write(writer, kind)
                    blocker = writer.execute(text("select pg_backend_pid()")).scalar_one()
                    with ThreadPoolExecutor(max_workers=1) as pool:
                        future = pool.submit(close)
                        try:
                            self.wait_blocked(ready.get(timeout=8), blocker)
                        finally:
                            writer.commit()
                        future.result(timeout=10)

    def test_each_legacy_writer_waits_before_locking_source_and_rejects_close(self):
        from app.services import general_ledger
        for kind in ("manual", "business", "reverse", "borrow", "cancel", "invoice", "purchase", "refund", "delete"):
            with self.subTest(kind=kind):
                self.setup_tenant(kind)
                ready = Queue()
                def write():
                    with self.session() as db:
                        ready.put(db.execute(text("select pg_backend_pid()")).scalar_one())
                        self.write(db, kind)
                with self.session() as closer:
                    general_ledger.lock_ledger_period(closer, str(self.company))
                    blocker = closer.execute(text("select pg_backend_pid()")).scalar_one()
                    closer.execute(text("""insert into accounting_period_locks(company_id,period_start,period_end,is_active)
                        values(:company,:day,:day,true)"""), {"company": self.company, "day": self.day})
                    with ThreadPoolExecutor(max_workers=1) as pool:
                        future = pool.submit(write)
                        try:
                            self.wait_blocked(ready.get(timeout=8), blocker)
                            with self.session() as observer:
                                observer.execute(text("set local lock_timeout='1s'"))
                                observer.execute(text("select id from account_transactions where id=:id for update"),
                                                 {"id": self.original})
                                observer.execute(text("select id from parties where id=:id for update"),
                                                 {"id": self.party})
                                observer.execute(text("select id from purchases where id=:id for update"),
                                                 {"id": self.purchase})
                                if kind == "refund":
                                    observer.execute(text("select id from refund_settlements where id=:id for update"),
                                                     {"id": self.refund})
                        finally:
                            closer.commit()
                        with self.assertRaises(HTTPException) as error:
                            future.result(timeout=10)
                        self.assertEqual(error.exception.status_code, 409 if kind == "delete" else 422)
                if kind == "delete":
                    with self.session() as db:
                        self.assertEqual(db.execute(text("select count(*) from account_transactions where id=:id"),
                                                    {"id": self.original}).scalar_one(), 1)

    def test_each_legacy_writer_rejects_stale_repeatable_read_snapshot(self):
        for kind in ("manual", "business", "reverse", "borrow", "cancel", "invoice", "purchase", "refund", "delete"):
            with self.subTest(kind=kind):
                self.setup_tenant(kind)
                with Session(self.engine) as db:
                    db.connection(execution_options={"isolation_level": "REPEATABLE READ"})
                    db.info.update(tenant_context={"company_id": str(self.company), "user_id": str(self.owner),
                                                   "role": "owner"}, tenali_managed_schema=True)
                    db.execute(text("set local role tenali_runtime"))
                    db.execute(text("""select set_config('app.tenant_id',:company,true),
                        set_config('app.actor_user_id',:actor,true)"""),
                        {"company": str(self.company), "actor": str(self.owner)})
                    db.execute(text("select count(*) from accounting_period_locks")).scalar_one()
                    with self.session() as closer:
                        self.close(closer)
                    with self.assertRaises(HTTPException) as error:
                        self.write(db, kind)
                    self.assertEqual(error.exception.status_code, 422)
                    self.assertIn("READ COMMITTED", error.exception.detail)
                    db.rollback()

    def test_shipping_sac_creation_rolls_back_with_order_transaction(self):
        from app.services.shop_orders_service import _ensure_shipping_sac
        self.setup_tenant()
        with self.session() as db:
            _ensure_shipping_sac(db, str(self.company), {"shipping_sac": "9968",
                                                         "shipping_gst_rate": Decimal("18")})
            self.assertEqual(db.execute(text("select count(*) from hsn_masters where company_id=:company"),
                                        {"company": self.company}).scalar_one(), 1)
            db.rollback()
        with self.session() as db:
            self.assertEqual(db.execute(text("select count(*) from hsn_masters where company_id=:company"),
                                        {"company": self.company}).scalar_one(), 0)

    def cod_setup(self):
        from app.schemas.billing import InvoiceCreate
        from app.schemas.checkout import CodSettlementInput, CodSettlementItem
        from app.services.billing_service import BillingService
        self.setup_tenant()
        with self.session() as db:
            invoice = BillingService(db).create_invoice(str(self.company), InvoiceCreate(
                customer_party_id=self.party, invoice_date=self.day, subtotal=Decimal("10"),
                idempotency_key="cod-period-invoice"), commit=False)
        shopper, order = uuid4(), uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into shopper_accounts(id,company_id,email,display_name,password_hash)
                values(:id,:company,:email,'Shopper','test')"""),
                {"id": shopper, "company": self.company, "email": f"{shopper}@example.invalid"})
            conn.execute(text("""insert into shop_orders
                (id,company_id,shopper_id,request_key,request_hash,status,items,address,subtotal_paise,
                 shipping_paise,total_paise,pickup_location,payment_method,invoice_id)
                values(:id,:company,:shopper,:key,'test','dispatched','[]','{}',1000,0,1000,'',
                       'cod',:invoice)"""),
                {"id": order, "company": self.company, "shopper": shopper, "key": uuid4(), "invoice": invoice["id"]})
        payload = CodSettlementInput(courier="Courier", settlement_reference="Period test",
            settlement_date=self.day, account_id=self.bank,
            items=[CodSettlementItem(order_id=order, amount=Decimal("10"))])
        return order, payload

    def test_cod_settlement_waits_before_locking_order_and_rejects_close(self):
        from app.services import general_ledger
        from app.services.shop_orders_service import record_cod_settlement
        order, payload = self.cod_setup()
        ready = Queue()
        def settle():
            with self.session() as db:
                ready.put(db.execute(text("select pg_backend_pid()")).scalar_one())
                record_cod_settlement(db, str(self.company), payload)
        with self.session() as closer:
            general_ledger.lock_ledger_period(closer, str(self.company))
            blocker = closer.execute(text("select pg_backend_pid()")).scalar_one()
            closer.execute(text("""insert into accounting_period_locks(company_id,period_start,period_end,is_active)
                values(:company,:day,:day,true)"""), {"company": self.company, "day": self.day})
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(settle)
                try:
                    self.wait_blocked(ready.get(timeout=8), blocker)
                    with self.session() as observer:
                        observer.execute(text("set local lock_timeout='1s'"))
                        observer.execute(text("select id from shop_orders where id=:id for update"), {"id": order})
                finally:
                    closer.commit()
                with self.assertRaises(HTTPException) as error:
                    future.result(timeout=10)
                self.assertEqual(error.exception.status_code, 422)
        with self.session() as db:
            self.assertEqual(db.execute(text("select count(*) from cod_settlements where company_id=:company"),
                                        {"company": self.company}).scalar_one(), 0)

    def test_cod_settlement_posts_when_period_open(self):
        from app.services.shop_orders_service import record_cod_settlement
        order, payload = self.cod_setup()
        with self.session() as db:
            result = record_cod_settlement(db, str(self.company), payload)
            self.assertEqual(result["received_amount"], Decimal("10"))
            self.assertEqual(str(result["items"][0]["order_id"]), str(order))

    def test_close_waits_for_inflight_cod_settlement(self):
        from app.services.shop_orders_service import record_cod_settlement
        _, payload = self.cod_setup()
        ready, close_ready = Queue(), Queue()
        staged, release = Event(), Event()
        def settle():
            with self.session() as db:
                ready.put(db.execute(text("select pg_backend_pid()")).scalar_one())
                def before_commit(_):
                    staged.set()
                    if not release.wait(10):
                        raise TimeoutError("COD settlement release timed out")
                event.listen(db, "before_commit", before_commit, once=True)
                return record_cod_settlement(db, str(self.company), payload)
        def close():
            with self.session() as db:
                close_ready.put(db.execute(text("select pg_backend_pid()")).scalar_one())
                self.close(db)
        with ThreadPoolExecutor(max_workers=2) as pool:
            writer = pool.submit(settle)
            try:
                blocker = ready.get(timeout=8)
                self.assertTrue(staged.wait(8), "COD settlement did not reach commit")
                closer = pool.submit(close)
                self.wait_blocked(close_ready.get(timeout=8), blocker)
            finally:
                release.set()
            writer.result(timeout=10)
            closer.result(timeout=10)

    def test_cod_settlement_rejects_stale_repeatable_read_snapshot(self):
        from app.services.shop_orders_service import record_cod_settlement
        _, payload = self.cod_setup()
        with Session(self.engine) as db:
            db.connection(execution_options={"isolation_level": "REPEATABLE READ"})
            db.info.update(tenant_context={"company_id": str(self.company), "user_id": str(self.owner),
                                           "role": "owner"}, tenali_managed_schema=True)
            db.execute(text("set local role tenali_runtime"))
            db.execute(text("""select set_config('app.tenant_id',:company,true),
                set_config('app.actor_user_id',:actor,true)"""),
                {"company": str(self.company), "actor": str(self.owner)})
            db.execute(text("select count(*) from accounting_period_locks")).scalar_one()
            with self.session() as closer:
                self.close(closer)
            with self.assertRaises(HTTPException) as error:
                record_cod_settlement(db, str(self.company), payload)
            self.assertEqual(error.exception.status_code, 422)
            self.assertIn("READ COMMITTED", error.exception.detail)
            db.rollback()

    def prepaid_setup(self):
        order, _ = self.cod_setup()
        with self.engine.begin() as conn:
            store = conn.execute(text("select id from stores where company_id=:company and is_default"),
                                 {"company": self.company}).scalar_one()
            conn.execute(text("update stores set settlement_account_id=:bank where id=:store"),
                         {"bank": self.bank, "store": store})
            conn.execute(text("""update shop_orders set status='awaiting_payment',payment_method='prepaid',
                invoice_id=null,store_id=:store,razorpay_order_id=:provider_order,credentials='fixture'
                where id=:id"""), {"id": order, "store": store, "provider_order": f"order_{order.hex}"})
        return order

    def test_online_capture_waits_for_close_without_order_lock(self):
        from app.schemas.accounts import PeriodLockReopen
        from app.services import general_ledger, shop_checkout
        from app.services.accounts_service import AccountsService
        from app.services.shop_orders_service import retry_advance
        order = self.prepaid_setup()
        ready = Queue()
        def capture():
            with self.session() as db, Session(self.engine) as identity:
                ready.put(db.execute(text("select pg_backend_pid()")).scalar_one())
                return shop_checkout.confirm_payment(db, identity, str(self.company), str(order), f"pay_{order.hex}")
        with patch.object(shop_checkout.providers, "decrypt_credentials", return_value={}), \
             patch.object(shop_checkout.providers, "captured_payment"):
            with self.session() as closer:
                general_ledger.lock_ledger_period(closer, str(self.company))
                blocker = closer.execute(text("select pg_backend_pid()")).scalar_one()
                lock_id = closer.execute(text("""insert into accounting_period_locks(company_id,period_start,period_end,is_active)
                    values(:company,:day,:day,true) returning id"""),
                    {"company": self.company, "day": date.today()}).scalar_one()
                with ThreadPoolExecutor(max_workers=1) as pool:
                    future = pool.submit(capture)
                    try:
                        self.wait_blocked(ready.get(timeout=8), blocker)
                        with self.session() as observer:
                            observer.execute(text("set local lock_timeout='1s'"))
                            observer.execute(text("select id from shop_orders where id=:id for update"), {"id": order})
                    finally:
                        closer.commit()
                    result = future.result(timeout=10)
                    self.assertIsNone(result["advance_transaction_id"])
                    self.assertIn("closed", result["review_reason"].lower())
            with self.session() as db, Session(self.engine) as identity:
                repeated = shop_checkout.confirm_payment(db, identity, str(self.company), str(order), f"pay_{order.hex}")
                self.assertIsNone(repeated["advance_transaction_id"])
            with self.session() as db:
                AccountsService(db).reopen_period(str(lock_id), str(self.company), PeriodLockReopen(reopen_reason="Review"))
            with self.session() as db:
                posted = retry_advance(db, str(self.company), str(order))
                self.assertIsNotNone(posted["advance_transaction_id"])
                count = db.execute(text("""select count(*) from account_transactions
                    where company_id=:company and source_type='shop_order' and source_id=:order"""),
                    {"company": self.company, "order": order}).scalar_one()
                self.assertEqual(count, 1)

    def test_close_waits_for_inflight_online_capture(self):
        from app.services import general_ledger, shop_checkout
        order = self.prepaid_setup()
        ready, close_ready = Queue(), Queue()
        staged, release = Event(), Event()
        def capture():
            with self.session() as db, Session(self.engine) as identity:
                ready.put(db.execute(text("select pg_backend_pid()")).scalar_one())
                def before_commit(_):
                    staged.set()
                    if not release.wait(10):
                        raise TimeoutError("Online capture release timed out")
                event.listen(db, "before_commit", before_commit, once=True)
                return shop_checkout.confirm_payment(db, identity, str(self.company), str(order), f"pay_{order.hex}")
        def close():
            with self.session() as db:
                close_ready.put(db.execute(text("select pg_backend_pid()")).scalar_one())
                general_ledger.lock_ledger_period(db, str(self.company))
                db.execute(text("""insert into accounting_period_locks(company_id,period_start,period_end,is_active)
                    values(:company,:day,:day,true)"""), {"company": self.company, "day": date.today()})
                db.commit()
        with patch.object(shop_checkout.providers, "decrypt_credentials", return_value={}), \
             patch.object(shop_checkout.providers, "captured_payment"):
            with ThreadPoolExecutor(max_workers=2) as pool:
                writer = pool.submit(capture)
                try:
                    blocker = ready.get(timeout=8)
                    self.assertTrue(staged.wait(8), "Capture did not reach commit")
                    closer = pool.submit(close)
                    self.wait_blocked(close_ready.get(timeout=8), blocker)
                finally:
                    release.set()
                self.assertIsNotNone(writer.result(timeout=10)["advance_transaction_id"])
                closer.result(timeout=10)

    def test_provider_verification_does_not_hold_period_or_order_lock(self):
        from app.services import general_ledger, shop_checkout
        order = self.prepaid_setup()
        verifying, release = Event(), Event()
        def verify(*_):
            verifying.set()
            if not release.wait(10):
                raise TimeoutError("Provider verification release timed out")
        def capture():
            with self.session() as db, Session(self.engine) as identity:
                return shop_checkout.confirm_payment(db, identity, str(self.company), str(order), f"pay_{order.hex}")
        with patch.object(shop_checkout.providers, "decrypt_credentials", return_value={}), \
             patch.object(shop_checkout.providers, "captured_payment", side_effect=verify):
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(capture)
                try:
                    self.assertTrue(verifying.wait(8), "Provider verification did not start")
                    with self.session() as closer:
                        closer.execute(text("set local lock_timeout='1s'"))
                        general_ledger.lock_ledger_period(closer, str(self.company))
                        closer.execute(text("select id from shop_orders where id=:id for update"), {"id": order})
                        closer.execute(text("""insert into accounting_period_locks(company_id,period_start,period_end,is_active)
                            values(:company,:day,:day,true)"""), {"company": self.company, "day": date.today()})
                        closer.commit()
                finally:
                    release.set()
                result = future.result(timeout=10)
                self.assertIsNone(result["advance_transaction_id"])
                self.assertIn("closed", result["review_reason"].lower())

    def test_concurrent_online_capture_posts_only_one_advance(self):
        from app.services import shop_checkout
        order = self.prepaid_setup()
        barrier = Barrier(2)
        def verify(*_):
            barrier.wait(timeout=8)
        def capture():
            with self.session() as db, Session(self.engine) as identity:
                return shop_checkout.confirm_payment(db, identity, str(self.company), str(order), f"pay_{order.hex}")
        with patch.object(shop_checkout.providers, "decrypt_credentials", return_value={}), \
             patch.object(shop_checkout.providers, "captured_payment", side_effect=verify):
            with ThreadPoolExecutor(max_workers=2) as pool:
                first, second = pool.submit(capture), pool.submit(capture)
                results = [first.result(timeout=12), second.result(timeout=12)]
        self.assertIsNotNone(results[0]["advance_transaction_id"])
        self.assertEqual(results[0]["advance_transaction_id"], results[1]["advance_transaction_id"])
        with self.session() as db:
            count = db.execute(text("""select count(*) from account_transactions
                where company_id=:company and source_type='shop_order' and source_id=:order"""),
                {"company": self.company, "order": order}).scalar_one()
            self.assertEqual(count, 1)

    def test_online_retry_and_refund_wait_before_order_lock(self):
        from app.schemas.checkout import OrderCancel
        from app.services import general_ledger, shop_checkout, shop_orders_service
        for action in ("retry", "refund"):
            with self.subTest(action=action):
                order = self.prepaid_setup()
                if action == "retry":
                    with self.engine.begin() as conn:
                        conn.execute(text("""update stores set settlement_account_id=null
                            where id=(select store_id from shop_orders where id=:id)"""), {"id": order})
                with patch.object(shop_checkout.providers, "decrypt_credentials", return_value={}), \
                     patch.object(shop_checkout.providers, "captured_payment"):
                    with self.session() as db, Session(self.engine) as identity:
                        captured = shop_checkout.confirm_payment(db, identity, str(self.company), str(order), f"pay_{order.hex}")
                if action == "retry":
                    self.assertIsNone(captured["advance_transaction_id"])
                    with self.engine.begin() as conn:
                        conn.execute(text("""update stores set settlement_account_id=:bank
                            where id=(select store_id from shop_orders where id=:id)"""),
                            {"id": order, "bank": self.bank})
                ready = Queue()
                def write():
                    with self.session() as db:
                        ready.put(db.execute(text("select pg_backend_pid()")).scalar_one())
                        if action == "retry":
                            return shop_orders_service.retry_advance(db, str(self.company), str(order))
                        return shop_orders_service.cancel_order(db, str(self.company), str(order), OrderCancel(
                            reason="Refund", refund_confirmed=True, refund_reference="rfnd_period",
                            refund_account_id=self.bank))
                with self.session() as closer:
                    general_ledger.lock_ledger_period(closer, str(self.company))
                    blocker = closer.execute(text("select pg_backend_pid()")).scalar_one()
                    closer.execute(text("""insert into accounting_period_locks(company_id,period_start,period_end,is_active)
                        values(:company,:day,:day,true)"""), {"company": self.company, "day": date.today()})
                    with ThreadPoolExecutor(max_workers=1) as pool:
                        future = pool.submit(write)
                        try:
                            self.wait_blocked(ready.get(timeout=8), blocker)
                            with self.session() as observer:
                                observer.execute(text("set local lock_timeout='1s'"))
                                observer.execute(text("select id from shop_orders where id=:id for update"), {"id": order})
                        finally:
                            closer.commit()
                        with self.assertRaises(HTTPException) as error:
                            future.result(timeout=10)
                        self.assertEqual(error.exception.status_code, 409 if action == "retry" else 422)
                        self.assertIn("closed", error.exception.detail.lower())
                with self.session() as db:
                    count = db.execute(text("""select count(*) from account_transactions
                        where company_id=:company and source_type=:source"""),
                        {"company": self.company, "source": "shop_order" if action == "retry" else "shop_order_refund"}).scalar_one()
                    self.assertEqual(count, 0)

    def test_close_waits_for_online_retry_and_refund(self):
        from app.schemas.checkout import OrderCancel
        from app.services import general_ledger, shop_checkout, shop_orders_service
        for action in ("retry", "refund"):
            with self.subTest(action=action):
                order = self.prepaid_setup()
                if action == "retry":
                    with self.engine.begin() as conn:
                        conn.execute(text("""update stores set settlement_account_id=null
                            where id=(select store_id from shop_orders where id=:id)"""), {"id": order})
                with patch.object(shop_checkout.providers, "decrypt_credentials", return_value={}), \
                     patch.object(shop_checkout.providers, "captured_payment"):
                    with self.session() as db, Session(self.engine) as identity:
                        shop_checkout.confirm_payment(db, identity, str(self.company), str(order), f"pay_{order.hex}")
                if action == "retry":
                    with self.engine.begin() as conn:
                        conn.execute(text("""update stores set settlement_account_id=:bank
                            where id=(select store_id from shop_orders where id=:id)"""),
                            {"id": order, "bank": self.bank})
                ready, close_ready = Queue(), Queue()
                staged, release = Event(), Event()
                def write():
                    with self.session() as db:
                        ready.put(db.execute(text("select pg_backend_pid()")).scalar_one())
                        def before_commit(_):
                            staged.set()
                            if not release.wait(10):
                                raise TimeoutError("Online writer release timed out")
                        event.listen(db, "before_commit", before_commit, once=True)
                        if action == "retry":
                            return shop_orders_service.retry_advance(db, str(self.company), str(order))
                        return shop_orders_service.cancel_order(db, str(self.company), str(order), OrderCancel(
                            reason="Refund", refund_confirmed=True, refund_reference=f"rfnd_{order.hex}",
                            refund_account_id=self.bank))
                def close():
                    with self.session() as db:
                        close_ready.put(db.execute(text("select pg_backend_pid()")).scalar_one())
                        general_ledger.lock_ledger_period(db, str(self.company))
                        closer_date = date.today()
                        db.execute(text("""insert into accounting_period_locks(company_id,period_start,period_end,is_active)
                            values(:company,:day,:day,true)"""), {"company": self.company, "day": closer_date})
                        db.commit()
                with ThreadPoolExecutor(max_workers=2) as pool:
                    writer = pool.submit(write)
                    try:
                        blocker = ready.get(timeout=8)
                        self.assertTrue(staged.wait(8), "Online writer did not reach commit")
                        closer = pool.submit(close)
                        self.wait_blocked(close_ready.get(timeout=8), blocker)
                    finally:
                        release.set()
                    result = writer.result(timeout=10)
                    self.assertTrue(result["advance_transaction_id"] if action == "retry" else result["status"] == "refunded")
                    closer.result(timeout=10)

    def test_online_writers_reject_stale_repeatable_read_snapshot(self):
        from app.schemas.checkout import OrderCancel
        from app.services import general_ledger, shop_checkout, shop_orders_service
        for action in ("capture", "retry", "refund"):
            with self.subTest(action=action), Session(self.engine) as db, Session(self.engine) as identity:
                order = self.prepaid_setup()
                db.connection(execution_options={"isolation_level": "REPEATABLE READ"})
                db.info.update(tenant_context={"company_id": str(self.company), "user_id": str(self.owner),
                                               "role": "owner"}, tenali_managed_schema=True)
                db.execute(text("set local role tenali_runtime"))
                db.execute(text("""select set_config('app.tenant_id',:company,true),
                    set_config('app.actor_user_id',:actor,true)"""),
                    {"company": str(self.company), "actor": str(self.owner)})
                db.execute(text("select count(*) from accounting_period_locks")).scalar_one()
                with self.session() as closer:
                    general_ledger.lock_ledger_period(closer, str(self.company))
                    closer.execute(text("""insert into accounting_period_locks(company_id,period_start,period_end,is_active)
                        values(:company,:day,:day,true)"""), {"company": self.company, "day": date.today()})
                    closer.commit()
                with patch.object(shop_checkout.providers, "decrypt_credentials", return_value={}), \
                     patch.object(shop_checkout.providers, "captured_payment"):
                    with self.assertRaises(HTTPException) as error:
                        if action == "capture":
                            shop_checkout.confirm_payment(db, identity, str(self.company), str(order), f"pay_{order.hex}")
                        elif action == "retry":
                            shop_orders_service.retry_advance(db, str(self.company), str(order))
                        else:
                            shop_orders_service.cancel_order(db, str(self.company), str(order), OrderCancel(reason="Refund"))
                self.assertEqual(error.exception.status_code, 422)
                self.assertIn("READ COMMITTED", error.exception.detail)
                db.rollback()
