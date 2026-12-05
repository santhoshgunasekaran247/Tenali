"""Synthetic online-order coverage; no stock or GST valuation is implemented."""
import json
import os
from concurrent.futures import ThreadPoolExecutor
from queue import Queue
import time
import unittest
from decimal import Decimal
from unittest.mock import patch
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

import test_borrowing_gl_review_postgres as support


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the isolated PostgreSQL runner")
class OnlineOrderAccountingTests(unittest.TestCase):
    revision_target = "085_inventory_runtime_fence"
    session = support.BorrowingGLReviewPostgresTests.session

    @classmethod
    def setUpClass(cls):
        support.BorrowingGLReviewPostgresTests.setUpClass.__func__(cls)

    @classmethod
    def tearDownClass(cls):
        support.BorrowingGLReviewPostgresTests.tearDownClass.__func__(cls)

    def setUp(self):
        support.BorrowingGLReviewPostgresTests.setUp(self)
        flags = patch.dict(os.environ, {
            "TENALI_GENERAL_LEDGER_ENABLED": "false",
            "TENALI_SALES_GL_ENABLED": "false",
            "TENALI_SALES_COLLECTION_GL_ENABLED": "false",
            "TENALI_CASH_GL_ENABLED": "false",
        })
        flags.start()
        self.addCleanup(flags.stop)
        self.product, self.shopper, self.account = uuid4(), uuid4(), uuid4()
        with self.engine.begin() as conn:
            self.store = conn.execute(text("select id from stores where company_id=:company and is_default"),
                                      {"company": self.company}).scalar_one()
            conn.execute(text("update companies set gst_registered=false,address='Seller' where id=:company"),
                         {"company": self.company})
            conn.execute(text("update stores set state_code='29',allows_pickup=true where id=:store"),
                         {"store": self.store})
            self.online = conn.execute(text("""insert into stores
                (company_id,code,name,kind,holds_stock,fulfilment_store_id)
                values(:company,'WEB','Online','online',false,:store) returning id"""),
                {"company": self.company, "store": self.store}).scalar_one()
            conn.execute(text("""insert into products(id,company_id,portal_product_id,name)
                values(:id,:company,:code,'Synthetic goods')"""),
                {"id": self.product, "company": self.company, "code": str(self.product)})
            conn.execute(text("""insert into shopper_accounts
                (id,company_id,email,display_name,password_hash,customer_party_id)
                values(:id,:company,:email,'Shopper','test',:party)"""),
                {"id": self.shopper, "company": self.company, "email": f"{self.shopper}@example.invalid",
                 "party": self.party})
            conn.execute(text("""insert into accounts(id,company_id,nickname,account_type)
                values(:id,:company,'Counter cash','cash')"""), {"id": self.account, "company": self.company})
            conn.execute(text("""insert into checkout_settings(company_id,credentials,shipping_paise,pickup_location)
                values(:company,'test',0,'Test')"""), {"company": self.company})
        from app.schemas.inventory import StockAdjustment
        from app.services.inventory_service import InventoryService
        with self.session() as db:
            InventoryService(db, str(self.company)).adjust_stock(str(self.product), StockAdjustment(
                direction="IN", quantity=Decimal("3"), store_id=self.store, notes="Synthetic opening quantity"),
                commit=False)

    def order(self, method, quantity=2):
        order = uuid4()
        pickup = method == "pay_at_pickup"
        with self.engine.begin() as conn:
            conn.execute(text("""insert into shop_orders
                (id,company_id,shopper_id,request_key,request_hash,status,items,address,subtotal_paise,
                 shipping_paise,total_paise,pickup_location,payment_method,store_id,shipping_provider,
                 pickup_store_id,fulfilment_method)
                values(:id,:company,:shopper,:key,'test','confirmed',cast(:items as jsonb),cast(:address as jsonb),
                       :total,0,:total,'Test',:method,:online,'self',:pickup,:fulfilment)"""),
                {"id": order, "company": self.company, "shopper": self.shopper, "key": uuid4(),
                 "total": quantity * 1000, "method": method, "online": self.online,
                 "pickup": self.store if pickup else None, "fulfilment": "pickup" if pickup else "delivery",
                 "items": json.dumps([{"product_id": str(self.product), "variant_id": None,
                                       "name": "Synthetic goods", "quantity": quantity, "unit_paise": 1000}]),
                 "address": json.dumps({"address": "Buyer", "state": "Karnataka"})})
        return order

    def test_registered_zero_and_taxable_products_and_unregistered_sale(self):
        from app.schemas.billing import InvoiceCreate
        from app.schemas.inventory import StockAdjustment
        from app.services.billing_service import BillingService
        from app.services.inventory_service import InventoryService

        zero_product = uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into hsn_masters(company_id,code,description,gst_rate)
                values(:company,'1001','Zero-rate goods',0),(:company,'1002','Taxable goods',18)"""),
                {"company": self.company})
            conn.execute(text("update products set hsn_code='1002' where id=:product"), {"product": self.product})
            conn.execute(text("""insert into products(id,company_id,portal_product_id,name,hsn_code)
                values(:id,:company,:code,'Zero-rate goods','1001')"""),
                {"id": zero_product, "company": self.company, "code": str(zero_product)})
            conn.execute(text("""update companies set gst_registered=true,gst_number='33ABCDE1234F1Z5',
                prices_include_gst=false where id=:company"""), {"company": self.company})
        with self.session() as db:
            InventoryService(db, str(self.company)).adjust_stock(str(zero_product), StockAdjustment(
                direction="IN", quantity=Decimal("3"), store_id=self.store, notes="Synthetic opening quantity"),
                commit=False)

        def invoice():
            return InvoiceCreate(customer_party_id=self.party, store_id=self.store,
                                 billing_address="Buyer", place_of_supply="33 - Tamil Nadu",
                                 idempotency_key=str(uuid4()), lines=[
                                     {"product_id": zero_product, "description": "Zero",
                                      "quantity": "1", "rate": "100", "gst_rate": "18"},
                                     {"product_id": self.product, "description": "Taxable",
                                      "quantity": "1", "rate": "100", "gst_rate": "0"},
                                 ])

        with self.session() as db:
            registered = BillingService(db).create_invoice(str(self.company), invoice(), commit=False)
            self.assertEqual(Decimal(registered["document_data"]["gst_total"]), Decimal("18"))
            self.assertEqual([Decimal(line["gst_rate"]) for line in registered["document_data"]["lines"]],
                             [Decimal("0"), Decimal("18")])
        with self.engine.begin() as conn:
            conn.execute(text("update companies set gst_registered=false where id=:company"),
                         {"company": self.company})
        with self.session() as db:
            unregistered = BillingService(db).create_invoice(str(self.company), invoice(), commit=False)
            self.assertEqual(unregistered["document_data"]["document_title"], "BILL OF SUPPLY")
            self.assertEqual(Decimal(unregistered["document_data"]["gst_total"]), Decimal("0"))
            self.assertEqual([Decimal(line["gst_rate"]) for line in unregistered["document_data"]["lines"]],
                             [Decimal("0"), Decimal("0")])
            balances = db.execute(text("""select product_id,quantity from stock_balances
                where company_id=:company and store_id=:store and product_id in (:first,:second)"""),
                {"company": self.company, "store": self.store, "first": self.product,
                 "second": zero_product}).all()
            self.assertEqual(dict(balances), {self.product: Decimal("1"), zero_product: Decimal("1")})

    def fulfil(self, method, order):
        from app.schemas.checkout import CollectInput, DispatchInput
        from app.services.shop_orders_service import collect_pickup, dispatch_order
        with self.session() as db:
            if method == "cod":
                return dispatch_order(db, str(self.company), str(order), DispatchInput())
            return collect_pickup(db, str(self.company), str(order),
                                  CollectInput(account_id=self.account, payment_mode="cash"))

    def state(self, order):
        with self.session() as db:
            row = db.execute(text("select status,invoice_id from shop_orders where id=:id"),
                             {"id": order}).one()
            quantity = db.execute(text("""select quantity from stock_balances
                where company_id=:company and store_id=:store and product_id=:product"""),
                {"company": self.company, "store": self.store, "product": self.product}).scalar_one()
            counts = tuple(db.execute(text(f"select count(*) from {table} where company_id=:company"),
                                      {"company": self.company}).scalar_one()
                           for table in ("invoices", "receivables", "account_transactions",
                                         "gl_vouchers", "stock_movements"))
            return row, quantity, counts

    def activate_sales_policy(self):
        ar, income = uuid4(), uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into gl_accounts(id,company_id,code,name,account_type)
                values(:ar,:company,'AR','Receivable','asset'),(:income,:company,'REV','Revenue','income')"""),
                {"ar": ar, "income": income, "company": self.company})
            conn.execute(text("""insert into sales_gl_policies
                (company_id,receivable_account_id,revenue_account_id,reviewed_by,service_only,zero_tax_only,active)
                values(:company,:ar,:income,:owner,true,true,true)"""),
                {"company": self.company, "ar": ar, "income": income, "owner": self.owner})

    def test_uninvoiced_cod_and_pickup_cancel_without_money_or_stock_posting(self):
        from app.schemas.checkout import OrderCancel
        from app.services.shop_orders_service import cancel_order
        for method in ("cod", "pay_at_pickup"):
            with self.subTest(method=method):
                order = self.order(method)
                before = self.state(order)
                with self.session() as db:
                    result = cancel_order(db, str(self.company), str(order), OrderCancel(reason="Buyer cancelled"))
                    self.assertEqual(result["status"], "cancelled")
                after = self.state(order)
                self.assertEqual(after[0].status, "cancelled")
                self.assertIsNone(after[0].invoice_id)
                self.assertEqual(after[1:], before[1:])

    def test_cod_dispatch_and_pickup_collection_cancel_via_invoice(self):
        from app.schemas.checkout import OrderCancel
        from app.services.document_cancellation import Cancellation, cancel_document
        from app.services.shop_orders_service import cancel_order
        for method in ("cod", "pay_at_pickup"):
            with self.subTest(method=method):
                order = self.order(method)
                result = self.fulfil(method, order)
                self.assertEqual(result["status"], "dispatched" if method == "cod" else "collected")
                invoice = result["invoice_id"]
                self.assertIsNotNone(invoice)
                with self.session() as db:
                    row = db.execute(text("""select total,amount_received,sales_gl_voucher_id from invoices
                        where id=:invoice"""), {"invoice": invoice}).one()
                    self.assertEqual((row.total, row.amount_received, row.sales_gl_voucher_id),
                                     (Decimal("20"), Decimal("0" if method == "cod" else "20"), None))
                    self.assertEqual(db.execute(text("""select count(*) from account_transactions
                        where company_id=:company and source_type='invoice' and source_id=:invoice"""),
                        {"company": self.company, "invoice": invoice}).scalar_one(),
                        0 if method == "cod" else 1)
                with self.assertRaises(HTTPException) as error:
                    with self.session() as db:
                        cancel_order(db, str(self.company), str(order), OrderCancel(reason="Buyer cancelled"))
                self.assertEqual(error.exception.status_code, 409)
                if method == "pay_at_pickup":
                    with self.assertRaises(HTTPException) as error:
                        with self.session() as db:
                            cancel_document(db, str(self.company), "invoice", invoice,
                                            Cancellation(reason="Buyer cancelled"), commit=False)
                    self.assertEqual(error.exception.status_code, 422)
                with self.session() as db:
                    cancelled = cancel_document(db, str(self.company), "invoice", invoice,
                        Cancellation(reason="Buyer cancelled", reverse_payments=method == "pay_at_pickup"),
                        commit=False)
                    self.assertEqual(len(cancelled["refunds"]), 1 if method == "pay_at_pickup" else 0)
                with self.session() as db:
                    self.assertEqual(db.execute(text("select status from invoices where id=:id"),
                                                {"id": invoice}).scalar_one(), "CANCELLED")
                    refunds = db.execute(text("""select status,direction,amount from refund_settlements
                        where company_id=:company and document_id=:invoice"""),
                        {"company": self.company, "invoice": invoice}).all()
                    self.assertEqual(refunds, [] if method == "cod" else
                                     [("PENDING", "PAY_CUSTOMER", Decimal("20"))])
                self.assertEqual(self.state(order)[1], Decimal("3"))

    def test_cod_remittance_then_cancellation_creates_pending_refund_once(self):
        from datetime import date
        from app.schemas.checkout import CodSettlementInput, CodSettlementItem
        from app.services.document_cancellation import Cancellation, cancel_document
        from app.services.shop_orders_service import record_cod_settlement
        order = self.order("cod")
        invoice = self.fulfil("cod", order)["invoice_id"]
        payload = CodSettlementInput(courier="Synthetic courier", settlement_reference="remit-1",
            settlement_date=date.today(), account_id=self.account,
            items=[CodSettlementItem(order_id=order, amount=Decimal("20"))])
        with self.session() as db:
            result = record_cod_settlement(db, str(self.company), payload)
            self.assertEqual(result["received_amount"], Decimal("20"))
        with self.assertRaises(HTTPException) as error:
            with self.session() as db:
                record_cod_settlement(db, str(self.company), payload)
        self.assertEqual(error.exception.status_code, 409)
        with self.session() as db:
            self.assertEqual(db.execute(text("""select count(*) from receivable_payments
                where company_id=:company"""), {"company": self.company}).scalar_one(), 1)
            cancelled = cancel_document(db, str(self.company), "invoice", invoice,
                                        Cancellation(reason="Buyer cancelled", reverse_payments=True), commit=False)
            self.assertEqual(len(cancelled["refunds"]), 1)
        with self.session() as db:
            self.assertEqual(db.execute(text("""select status,direction,amount from refund_settlements
                where company_id=:company and document_id=:invoice"""),
                {"company": self.company, "invoice": invoice}).one(),
                ("PENDING", "PAY_CUSTOMER", Decimal("20")))
        self.assertEqual(self.state(order)[1], Decimal("3"))

    def test_enabled_flags_without_sales_policy_do_not_link_goods_to_ledger(self):
        with patch.dict(os.environ, {"TENALI_GENERAL_LEDGER_ENABLED": "true", "TENALI_SALES_GL_ENABLED": "true",
                                     "TENALI_SALES_COLLECTION_GL_ENABLED": "true", "TENALI_CASH_GL_ENABLED": "true"}):
            for method in ("cod", "pay_at_pickup"):
                with self.subTest(method=method):
                    order = self.order(method, quantity=1)
                    invoice = self.fulfil(method, order)["invoice_id"]
                    with self.session() as db:
                        self.assertIsNone(db.execute(text("select sales_gl_voucher_id from invoices where id=:id"),
                                                     {"id": invoice}).scalar_one())
                        self.assertEqual(db.execute(text("select count(*) from gl_vouchers where company_id=:company"),
                                                    {"company": self.company}).scalar_one(), 0)

    def test_insufficient_stock_moves_both_orders_to_review_without_posting(self):
        for method in ("cod", "pay_at_pickup"):
            with self.subTest(method=method):
                order = self.order(method, quantity=4)
                before = self.state(order)
                with self.assertRaises(HTTPException) as error:
                    self.fulfil(method, order)
                self.assertEqual(error.exception.status_code, 409)
                after = self.state(order)
                self.assertEqual(after[0].status, "fulfilment_review")
                self.assertIsNone(after[0].invoice_id)
                self.assertEqual(after[1:], before[1:])

    def test_active_service_sales_policy_rejects_goods_without_partial_posting(self):
        self.activate_sales_policy()
        with patch.dict(os.environ, {"TENALI_GENERAL_LEDGER_ENABLED": "true", "TENALI_SALES_GL_ENABLED": "true"}):
            for method in ("cod", "pay_at_pickup"):
                with self.subTest(method=method):
                    order = self.order(method)
                    before = self.state(order)
                    with self.assertRaises(HTTPException) as error:
                        self.fulfil(method, order)
                    self.assertEqual(error.exception.status_code, 409)
                    self.assertIn("Sales ledger", str(error.exception.detail))
                    after = self.state(order)
                    self.assertEqual(after[0].status, "fulfilment_review")
                    self.assertIsNone(after[0].invoice_id)
                    self.assertEqual(after[1:], before[1:])

    def test_unavailable_sales_integration_cannot_bypass_active_policy(self):
        self.activate_sales_policy()
        for method in ("cod", "pay_at_pickup"):
            with self.subTest(method=method):
                order = self.order(method, quantity=1)
                before = self.state(order)
                with self.assertRaises(HTTPException) as error:
                    self.fulfil(method, order)
                self.assertEqual(error.exception.status_code, 503)
                self.assertIn("Sales ledger", error.exception.detail)
                after = self.state(order)
                self.assertEqual(after[0].status, "confirmed")
                self.assertIsNone(after[0].invoice_id)
                self.assertEqual(after[1:], before[1:])

    def test_direct_invoice_insert_still_fails_database_fence(self):
        self.activate_sales_policy()
        with self.assertRaises(DBAPIError) as error:
            with self.session() as db:
                db.execute(text("""insert into invoices
                    (company_id,store_id,invoice_number,customer_party_id,invoice_date,subtotal,total)
                    values(:company,:store,:number,:party,current_date,10,10)"""),
                    {"company": self.company, "store": self.store, "number": str(uuid4()), "party": self.party})
        self.assertIn("Active sales ledger requires an invoice voucher", str(error.exception))
        with self.session() as db:
            self.assertEqual(db.execute(text("select count(*) from invoices where company_id=:company"),
                                        {"company": self.company}).scalar_one(), 0)

    def test_existing_unattested_invoice_replay_survives_later_activation(self):
        from app.schemas.billing import InvoiceCreate, InvoiceLineCreate
        from app.services.billing_service import BillingService
        payload = InvoiceCreate(customer_party_id=self.party, store_id=self.store, billing_address="Buyer",
            place_of_supply="29 - Karnataka", idempotency_key=str(uuid4()),
            lines=[InvoiceLineCreate(description="Synthetic service", quantity=1, rate=Decimal("10"))])
        retry = payload.model_copy(deep=True)
        with self.session() as db:
            invoice = BillingService(db).create_invoice(str(self.company), payload, commit=False)
        self.activate_sales_policy()
        with self.session() as db:
            replay = BillingService(db).create_invoice(str(self.company), retry, commit=False)
            self.assertEqual(str(replay["id"]), str(invoice["id"]))
            self.assertEqual(db.execute(text("select count(*) from invoices where company_id=:company"),
                                        {"company": self.company}).scalar_one(), 1)

    def test_invoice_waiting_on_policy_activation_returns_503(self):
        from app.schemas.billing import InvoiceCreate
        from app.services.billing_service import BillingService
        ar, income = uuid4(), uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into gl_accounts(id,company_id,code,name,account_type)
                values(:ar,:company,'AR','Receivable','asset'),(:income,:company,'REV','Revenue','income')"""),
                {"ar": ar, "income": income, "company": self.company})
        ready = Queue()
        def create_invoice():
            try:
                with self.session() as db:
                    ready.put(db.execute(text("select pg_backend_pid()")).scalar_one())
                    BillingService(db).create_invoice(str(self.company), InvoiceCreate(customer_party_id=self.party),
                                                      commit=False)
            except HTTPException as error:
                return error.status_code, error.detail
            return None
        pool = ThreadPoolExecutor(max_workers=1)
        try:
            with self.engine.begin() as activator:
                blocker = activator.execute(text("select pg_backend_pid()")).scalar_one()
                activator.execute(text("""insert into sales_gl_policies
                    (company_id,receivable_account_id,revenue_account_id,reviewed_by,service_only,zero_tax_only,active)
                    values(:company,:ar,:income,:owner,true,true,true)"""),
                    {"company": self.company, "ar": ar, "income": income, "owner": self.owner})
                future = pool.submit(create_invoice)
                pid = ready.get(timeout=8)
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    with self.engine.connect() as observer:
                        if blocker in observer.execute(text("select pg_blocking_pids(:pid)"),
                                                       {"pid": pid}).scalar_one():
                            break
                    if future.done():
                        self.fail(f"Invoice did not wait for policy activation: {future.result()}")
                    time.sleep(0.02)
                else:
                    self.fail("Invoice did not wait for policy activation")
            status, detail = future.result(timeout=10)
            self.assertEqual(status, 503)
            self.assertIn("Sales ledger", detail)
        finally:
            pool.shutdown(wait=True)
        with self.session() as db:
            self.assertEqual(db.execute(text("select count(*) from invoices where company_id=:company"),
                                        {"company": self.company}).scalar_one(), 0)
