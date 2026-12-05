"""Operational zero-tax goods sales on an owned disposable PostgreSQL cluster."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from decimal import Decimal
import json
import os
from pathlib import Path
import subprocess
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi import HTTPException, Request
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

import test_106_test_goods_sales_mapping_owned_postgres as support
import test_104_test_inventory_receipt_owned_postgres as receipt_support
import test_107_test_gst_partial_refunds_owned_postgres as refund_support


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the isolated PostgreSQL runner")
class TestGoodsSaleOwnedPostgres(unittest.TestCase):
    revision_target = "108_test_goods_sale_posting"
    setUpClass = classmethod(support.GoodsSalesMappingTests.setUpClass.__func__)
    tearDownClass = classmethod(support.GoodsSalesMappingTests.tearDownClass.__func__)
    session = support.GoodsSalesMappingTests.session
    product = support.GoodsSalesMappingTests.product
    create_review = support.GoodsSalesMappingTests.create_review
    insert_session = support.GoodsSalesMappingTests.insert_session
    proof = support.GoodsSalesMappingTests.proof
    set_proof = support.GoodsSalesMappingTests.set_proof
    allowlist = support.GoodsSalesMappingTests.allowlist
    fence = support.GoodsSalesMappingTests.fence
    _opening_voucher = support.GoodsSalesMappingTests._opening_voucher
    _api_context = support.GoodsSalesMappingTests._api_context
    insert_mapping = support.GoodsSalesMappingTests.insert_mapping
    permit = support.GoodsSalesMappingTests.permit

    def setUp(self):
        support.GoodsSalesMappingTests.setUp(self)
        self.permit()
        with self.session() as db:
            self.set_proof(db, self.proof(db, self.cookie))
            self.mapping, _ = self.insert_mapping(db)
        with self.engine.begin() as conn:
            conn.execute(text("""insert into test_goods_sales_posting_allowlist(company_id,reason)
                values(:company,'Disposable owned test')"""), {"company": self.company})
            conn.execute(text("""update companies set address='Test seller',gst_registered=false
                where id=:company"""), {"company": self.company})
            conn.execute(text("update parties set address='Test buyer' where id=:party"), {"party": self.party})
        self.flags = {"TENALI_GENERAL_LEDGER_ENABLED": "true", "TENALI_TEST_GOODS_SALES_POSTING_ENABLED": "true",
                      "TENALI_TEST_GOODS_SALES_POSTING_COMPANY_IDS": str(self.company),
                      "TENALI_SALES_GL_ENABLED": "false"}

    def payload(self, key="goods-sale-key-1", quantity="1", mapping=None):
        from app.api.routes.test_goods_sale import TestGoodsSaleInput
        from app.schemas.billing import InvoiceCreate, InvoiceLineCreate

        return TestGoodsSaleInput(mapping_id=mapping or self.mapping, confirm_zero_tax_unpaid_goods=True,
            invoice=InvoiceCreate(idempotency_key=key, customer_party_id=self.party, invoice_date=self.day,
                place_of_supply="01 - Test", lines=[InvoiceLineCreate(product_id=self.product_id,
                    description="Test goods", quantity=quantity, rate="10")]))

    def post(self, payload=None):
        from app.api.routes.test_goods_sale import create_invoice

        with Session(self.scoped) as db:
            request = self._api_context(db)
            return create_invoice(payload or self.payload(), request, db)

    def test_posts_all_evidence_and_retries_without_changes(self):
        with patch.dict(os.environ, self.flags):
            first = self.post()
            second = self.post()
        self.assertEqual(str(first["invoice"]["id"]), str(second["invoice"]["id"]))
        self.assertEqual(first["voucher_id"], second["voucher_id"])
        with self.engine.connect() as conn:
            stock = conn.execute(text("""select quantity from stock_balances where company_id=:company
                and store_id=:store and product_id=:product"""),
                {"company": self.company, "store": self.source_store, "product": self.product_id}).scalar_one()
            self.assertEqual(stock, Decimal("2"))
            event = conn.execute(text("""select quantity,value,after_quantity,after_value
                from inventory_valuation_events where company_id=:company and request_id=:request"""),
                {"company": self.company, "request": first["valuation_request_id"]}).one()
            self.assertEqual(tuple(event), (Decimal("1"), Decimal("3.33"), Decimal("2"), Decimal("6.67")))
            lines = conn.execute(text("""select account_id,debit,credit from gl_lines
                where company_id=:company and voucher_id=:voucher order by line_no"""),
                {"company": self.company, "voucher": first["voucher_id"]}).all()
            self.assertEqual(lines, [(self.ar, Decimal("10"), Decimal("0")),
                                     (self.revenue, Decimal("0"), Decimal("10")),
                                     (self.cogs, Decimal("3.33"), Decimal("0")),
                                     (self.asset, Decimal("0"), Decimal("3.33"))])

    def test_ui_validates_real_http_post_and_replay_serialization(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from app.api.routes.test_goods_sale import router
        from app.dependencies import get_db

        app = FastAPI()
        identity = {"company_id": str(self.company), "user_id": str(self.owner), "role": "owner"}
        @app.middleware("http")
        async def tenant(request, call_next):
            request.state.tenant = identity
            return await call_next(request)
        def db_override():
            with Session(self.scoped) as db:
                self._api_context(db)
                yield db
        app.dependency_overrides[get_db] = db_override
        app.include_router(router, prefix="/api/general-ledger")
        input_body = {"mapping_id": str(self.mapping), "confirm_zero_tax_unpaid_goods": True,
            "invoice": {"idempotency_key": "goods-http-retry", "customer_party_id": str(self.party),
                "store_id": str(self.source_store), "stock_store_id": str(self.source_store),
                "invoice_date": self.day.isoformat(), "place_of_supply": "01 - Test",
                "amount_received": "0", "auto_create_receivable": True,
                "lines": [{"product_id": str(self.product_id), "variant_id": None, "description": "Test goods",
                    "quantity": "1.000", "rate": "10.00", "gst_rate": "0"}]}}
        with patch.dict(os.environ, self.flags), TestClient(app) as client:
            responses = [client.post("/api/general-ledger/test-goods-sales-invoices", json=input_body) for _ in range(2)]
        for response in responses:
            self.assertEqual(response.status_code, 201, response.text)
        root = Path(__file__).resolve().parents[2]
        result = subprocess.run(["node", str(root / "web" / "tests" / "verify-goods-invoice-http.cjs")],
            input=json.dumps({"company": str(self.company), "input": input_body,
                              "responses": [response.json() for response in responses]}),
            text=True, capture_output=True, cwd=root, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_concurrent_same_key_replays_and_distinct_keys_compete_for_stock(self):
        with patch.dict(os.environ, self.flags):
            barrier = Barrier(2, timeout=15)
            def same():
                barrier.wait()
                return self.post(self.payload(key="same-key", quantity="1"))
            with ThreadPoolExecutor(max_workers=2) as pool:
                futures = [pool.submit(same) for _ in range(2)]
                a, b = [future.result(timeout=30) for future in futures]
            self.assertEqual(a["voucher_id"], b["voucher_id"])
            barrier = Barrier(2, timeout=15)
            def competing(key):
                barrier.wait()
                try:
                    return self.post(self.payload(key=key, quantity="2"))
                except HTTPException as error:
                    self.assertEqual(error.status_code, 422)
                    return None
            with ThreadPoolExecutor(max_workers=2) as pool:
                futures = [pool.submit(competing, key) for key in ("stock-key-a", "stock-key-b")]
                results = [future.result(timeout=30) for future in futures]
            self.assertEqual(sum(result is not None for result in results), 1)
        with self.engine.connect() as conn:
            self.assertEqual(conn.execute(text("select count(*) from test_goods_sales_links where company_id=:company"),
                                          {"company": self.company}).scalar_one(), 2)
            self.assertEqual(conn.execute(text("""select quantity from stock_balances where company_id=:company
                and store_id=:store and product_id=:product"""), {"company": self.company,
                "store": self.source_store, "product": self.product_id}).scalar_one(), Decimal("0"))

    def test_period_close_blocks_waiting_sale(self):
        started = Event()
        def attempt():
            started.set()
            try:
                return self.post()
            except HTTPException as error:
                return error
        with patch.dict(os.environ, self.flags), self.engine.connect() as closer:
            tx = closer.begin()
            closer.execute(text("select pg_advisory_xact_lock(hashtextextended(:key,0))"),
                           {"key": f"gl-period:{self.company}"})
            closer.execute(text("""insert into accounting_period_locks(company_id,period_start,period_end)
                values(:company,current_date,current_date)"""), {"company": self.company})
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(attempt)
                self.assertTrue(started.wait(5))
                time.sleep(0.2)
                self.assertFalse(future.done())
                tx.commit()
                result = future.result(timeout=30)
            self.assertIsInstance(result, HTTPException)
            self.assertEqual(result.status_code, 422)
        with self.engine.connect() as conn:
            self.assertEqual(conn.execute(text("select count(*) from invoices where company_id=:company"),
                                          {"company": self.company}).scalar_one(), 0)

    def test_database_guards_cancellation_collection_reversal_and_retry_history(self):
        with patch.dict(os.environ, self.flags):
            result = self.post()
        invoice, voucher = result["invoice"]["id"], result["voucher_id"]
        with self.session() as db:
            receivable = db.execute(text("select id from receivables where company_id=:company and invoice_id=:invoice"),
                                    {"company": self.company, "invoice": invoice}).scalar_one()
            for statement, params in (
                ("update invoices set status='CANCELLED' where company_id=:company and id=:invoice",
                 {"company": self.company, "invoice": invoice}),
                ("update receivables set status='SETTLED' where company_id=:company and id=:receivable",
                 {"company": self.company, "receivable": receivable}),
                ("""insert into receivable_payments(company_id,receivable_id,amount,payment_mode)
                    values(:company,:receivable,1,'cash')""",
                 {"company": self.company, "receivable": receivable}),
                ("delete from posting_requests where company_id=:company and response->>'id'=:invoice",
                 {"company": self.company, "invoice": str(invoice)}),
                ("""insert into gl_vouchers(company_id,voucher_date,description,source_type,source_id,payload_hash,reversal_of)
                    values(:company,current_date,'Forbidden','test',:source,repeat('a',64),:voucher)""",
                 {"company": self.company, "voucher": voucher, "source": str(uuid4())}),
                ("""insert into gl_vouchers(company_id,voucher_date,description,source_type,source_id,payload_hash)
                    values(:company,current_date,'Forged','test_goods_sale',:source,repeat('a',64))""",
                 {"company": self.company, "source": str(uuid4())}),
            ):
                with self.subTest(statement=statement), self.assertRaises(DBAPIError), db.begin_nested():
                    db.execute(text(statement), params)

    def test_feature_proof_mapping_and_stock_fail_closed(self):
        from app.api.routes.test_goods_sale import create_invoice

        with patch.dict(os.environ, {**self.flags, "TENALI_TEST_GOODS_SALES_POSTING_ENABLED": "false"}):
            with self.assertRaises(HTTPException) as error:
                self.post()
            self.assertEqual(error.exception.status_code, 404)
        with patch.dict(os.environ, {**self.flags, "TENALI_TEST_GOODS_SALES_POSTING_COMPANY_IDS": str(self.other)}):
            with self.assertRaises(HTTPException) as error:
                self.post()
            self.assertEqual(error.exception.status_code, 403)
        with patch.dict(os.environ, self.flags), Session(self.scoped) as db:
            request = self._api_context(db, protected=False)
            with self.assertRaises(HTTPException) as error:
                create_invoice(self.payload(), request, db)
            self.assertEqual(error.exception.status_code, 503)
        with patch.dict(os.environ, self.flags):
            paid = self.payload(key="paid-invoice")
            paid.invoice.amount_received = Decimal("1")
            multi = self.payload(key="multiple-lines")
            multi.invoice.lines.append(multi.invoice.lines[0].model_copy(deep=True))
            for payload in (paid, multi, self.payload(key="missing-mapping", mapping=uuid4()),
                            self.payload(key="insufficient-stock", quantity="4"),
                            self.payload(key="zero-rounded-cost", quantity="0.001")):
                with self.subTest(key=payload.invoice.idempotency_key), self.assertRaises(HTTPException) as error:
                    self.post(payload)
                self.assertEqual(error.exception.status_code, 422)
        with self.engine.connect() as conn:
            self.assertEqual(conn.execute(text("select count(*) from invoices where company_id=:company"),
                                          {"company": self.company}).scalar_one(), 0)
            self.assertEqual(conn.execute(text("select count(*) from test_goods_sales_links where company_id=:company"),
                                          {"company": self.company}).scalar_one(), 0)

    def test_changed_retry_and_application_cancellation_are_rejected(self):
        from app.schemas.collections import ReceivablePaymentCreate
        from app.services.collections_service import CollectionsService
        from app.services.document_cancellation import Cancellation, cancel_document

        with patch.dict(os.environ, self.flags):
            posted = self.post()
            for payload in (self.payload(quantity="2"), self.payload(mapping=uuid4())):
                with self.subTest(payload=payload), self.assertRaises(HTTPException) as error:
                    self.post(payload)
                self.assertEqual(error.exception.status_code, 409)
        with self.session() as db:
            with self.assertRaises(HTTPException) as error:
                cancel_document(db, str(self.company), "invoice", str(posted["invoice"]["id"]),
                                Cancellation(reason="Unsupported"))
            self.assertEqual(error.exception.status_code, 422)
            self.assertIn("unsupported", error.exception.detail)
            receivable = db.execute(text("select id from receivables where company_id=:company and invoice_id=:invoice"),
                                    {"company": self.company, "invoice": posted["invoice"]["id"]}).scalar_one()
            with self.assertRaises(HTTPException) as error:
                CollectionsService(db).collect_receivable(str(receivable), str(self.company),
                    ReceivablePaymentCreate(amount="1", account_id=uuid4(), payment_mode="cash",
                                            idempotency_key="collection-blocked"))
            self.assertEqual(error.exception.status_code, 422)
            self.assertIn("unsupported", error.exception.detail)

    def test_stale_review_and_revoked_reviewer_do_not_post(self):
        with self.engine.begin() as conn:
            conn.execute(text("update gl_accounts set is_active=false where id=:id"), {"id": self.cogs})
        with patch.dict(os.environ, self.flags), self.assertRaises(HTTPException) as error:
            self.post()
        self.assertEqual(error.exception.status_code, 422)
        with self.engine.begin() as conn:
            conn.execute(text("update gl_accounts set is_active=true where id=:id"), {"id": self.cogs})
            conn.execute(text("update tenant_users set is_active=false where id=:id"), {"id": self.owner})
        with patch.dict(os.environ, self.flags), self.assertRaises(HTTPException) as error:
            self.post()
        self.assertIn(error.exception.status_code, (401, 403))
        with self.engine.connect() as conn:
            self.assertEqual(conn.execute(text("select count(*) from invoices where company_id=:company"),
                                          {"company": self.company}).scalar_one(), 0)

    def test_ledger_failure_rolls_back_invoice_stock_and_valuation(self):
        with self.engine.begin() as conn:
            conn.execute(text("""create function public.test_fail_goods_ledger() returns trigger
                language plpgsql as $$ begin raise exception 'Injected ledger failure' using errcode='23514'; end $$"""))
            conn.execute(text("""create trigger test_fail_goods_ledger before insert on public.gl_lines
                for each row execute function public.test_fail_goods_ledger()"""))
        try:
            with patch.dict(os.environ, self.flags), self.assertRaises(HTTPException) as error:
                self.post()
            self.assertEqual(error.exception.status_code, 422)
            with self.engine.connect() as conn:
                for table in ("invoices", "receivables", "stock_movements", "test_goods_sales_links"):
                    self.assertEqual(conn.execute(text(f"select count(*) from {table} where company_id=:company"),
                                                  {"company": self.company}).scalar_one(), 0)
                self.assertEqual(conn.execute(text("""select count(*) from inventory_valuation_requests
                    where company_id=:company and source_type='test_goods_sale'"""),
                    {"company": self.company}).scalar_one(), 0)
                self.assertEqual(conn.execute(text("""select quantity from stock_balances where company_id=:company
                    and store_id=:store and product_id=:product"""), {"company": self.company,
                    "store": self.source_store, "product": self.product_id}).scalar_one(), Decimal("3"))
        finally:
            with self.engine.begin() as conn:
                conn.execute(text("drop trigger test_fail_goods_ledger on public.gl_lines"))
                conn.execute(text("drop function public.test_fail_goods_ledger()"))


class GoodsMappingAtSaleHead(support.GoodsSalesMappingTests):
    revision_target = "108_test_goods_sale_posting"


class InventoryReceiptsAtSaleHead(receipt_support.TestInventoryReceiptOwnedPostgres):
    revision_target = "108_test_goods_sale_posting"


class InventoryNestedFenceAtSaleHead(receipt_support.NestedFenceAtReceiptHeadTests):
    revision_target = "108_test_goods_sale_posting"


class PartialRefundsAtSaleHead(refund_support.TestPartialRefunds):
    revision_target = "108_test_goods_sale_posting"
