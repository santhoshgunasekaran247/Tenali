"""Legacy goods cancellation under a subsequently activated service policy."""
from datetime import date
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
import json
import os
from threading import Event
import unittest
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import event, text

import test_online_order_accounting_owned_postgres as support


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the isolated PostgreSQL runner")
class GoodsReturnPolicyTests(unittest.TestCase):
    revision_target = "085_inventory_runtime_fence"
    session = support.OnlineOrderAccountingTests.session
    setUp = support.OnlineOrderAccountingTests.setUp
    order = support.OnlineOrderAccountingTests.order
    fulfil = support.OnlineOrderAccountingTests.fulfil
    state = support.OnlineOrderAccountingTests.state
    activate_sales_policy = support.OnlineOrderAccountingTests.activate_sales_policy

    @classmethod
    def setUpClass(cls):
        support.OnlineOrderAccountingTests.setUpClass.__func__(cls)

    @classmethod
    def tearDownClass(cls):
        support.OnlineOrderAccountingTests.tearDownClass.__func__(cls)

    def test_existing_goods_invoice_return_rejected_after_policy_activation(self):
        from app.services.document_cancellation import Cancellation, cancel_document

        order = self.order("cod")
        invoice = self.fulfil("cod", order)["invoice_id"]
        self.activate_sales_policy()
        before = self.state(order)
        with self.assertRaises(HTTPException) as foreign:
            with self.session(self.other) as db:
                cancel_document(db, str(self.other), "invoice", invoice,
                                Cancellation(reason="Return"), commit=False)
        self.assertEqual(foreign.exception.status_code, 404)
        with self.assertRaises(HTTPException) as error:
            with self.session() as db:
                cancel_document(db, str(self.company), "invoice", invoice,
                                Cancellation(reason="Return", cancellation_date=date.today()), commit=False)
        self.assertEqual(error.exception.status_code, 422)
        self.assertEqual(self.state(order), before)
        with self.session() as db:
            self.assertEqual(db.execute(text("select status from invoices where id=:id"),
                                        {"id": invoice}).scalar_one(), "POSTED")

    def test_existing_received_goods_purchase_return_rejected_after_policy_activation(self):
        from app.services.document_cancellation import Cancellation, cancel_document

        document, payable, expense = uuid4(), uuid4(), uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into purchases
                (id,company_id,store_id,vendor_party_id,purchase_date,subtotal,total,receipt_type,
                 receipt_status,line_items)
                values(:id,:company,:store,:party,current_date,10,10,'PRODUCT','RECEIVED',cast(:lines as jsonb))"""),
                {"id": document, "company": self.company, "store": self.store, "party": self.party,
                 "lines": json.dumps([{"product_id": str(self.product), "quantity": "1"}])})
        with self.engine.begin() as conn:
            conn.execute(text("""insert into gl_accounts(id,company_id,code,name,account_type)
                values(:ap,:company,'AP','Payable','liability'),(:exp,:company,'EXP','Expense','expense')"""),
                {"ap": payable, "exp": expense, "company": self.company})
            conn.execute(text("""insert into purchase_gl_policies
                (company_id,payable_account_id,expense_account_id,reviewed_by,active)
                values(:company,:ap,:exp,:owner,true)"""),
                {"company": self.company, "ap": payable, "exp": expense, "owner": self.owner})
        with self.engine.connect() as conn:
            before = conn.execute(text("""select
                (select quantity from stock_balances where company_id=:company and product_id=:product),
                (select count(*) from stock_movements where company_id=:company),
                (select count(*) from gl_vouchers where company_id=:company)"""),
                {"company": self.company, "product": self.product}).one()
        with self.assertRaises(HTTPException) as foreign:
            with self.session(self.other) as db:
                cancel_document(db, str(self.other), "purchase", str(document),
                                Cancellation(reason="Return"), commit=False)
        self.assertEqual(foreign.exception.status_code, 404)
        with self.assertRaises(HTTPException) as error:
            with self.session() as db:
                cancel_document(db, str(self.company), "purchase", str(document),
                                Cancellation(reason="Return", cancellation_date=date.today()), commit=False)
        self.assertEqual(error.exception.status_code, 422)
        with self.engine.connect() as conn:
            self.assertEqual(conn.execute(text("""select
                (select quantity from stock_balances where company_id=:company and product_id=:product),
                (select count(*) from stock_movements where company_id=:company),
                (select count(*) from gl_vouchers where company_id=:company)"""),
                {"company": self.company, "product": self.product}).one(), before)
            self.assertEqual(conn.execute(text("select status from purchases where id=:id"),
                                          {"id": document}).scalar_one(), "POSTED")

    def test_existing_taxed_services_rejected_under_active_policies(self):
        from app.services.document_cancellation import Cancellation, cancel_document

        invoice, document, payable, expense = (uuid4() for _ in range(4))
        with self.engine.begin() as conn:
            conn.execute(text("""insert into invoices
                (id,company_id,store_id,customer_party_id,invoice_number,invoice_date,subtotal,gst_total,total)
                values(:id,:company,:store,:party,:number,current_date,100,18,118)"""),
                {"id": invoice, "company": self.company, "store": self.store, "party": self.party,
                 "number": invoice.hex})
            conn.execute(text("""insert into purchases
                (id,company_id,store_id,vendor_party_id,purchase_date,subtotal,gst_total,total,receipt_type)
                values(:id,:company,:store,:party,current_date,100,18,118,'SERVICE')"""),
                {"id": document, "company": self.company, "store": self.store, "party": self.party})
        self.activate_sales_policy()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into gl_accounts(id,company_id,code,name,account_type)
                values(:ap,:company,'AP','Payable','liability'),(:exp,:company,'EXP','Expense','expense')"""),
                {"ap": payable, "exp": expense, "company": self.company})
            conn.execute(text("""insert into purchase_gl_policies
                (company_id,payable_account_id,expense_account_id,reviewed_by,active)
                values(:company,:ap,:exp,:owner,true)"""),
                {"company": self.company, "ap": payable, "exp": expense, "owner": self.owner})
        for kind, table, identity in (("invoice", "invoices", invoice), ("purchase", "purchases", document)):
            with self.subTest(kind=kind):
                with self.assertRaises(HTTPException) as error:
                    with self.session() as db:
                        cancel_document(db, str(self.company), kind, str(identity),
                                        Cancellation(reason="Cancel"), commit=False)
                self.assertEqual(error.exception.status_code, 422)
                with self.session() as db:
                    self.assertEqual(db.execute(text(f"select status from {table} where id=:id"),
                                                {"id": identity}).scalar_one(), "POSTED")
                    self.assertEqual(db.execute(text("select count(*) from gl_vouchers where company_id=:company"),
                                                {"company": self.company}).scalar_one(), 0)

    def test_line_only_tax_rejects_before_writes_for_both_document_kinds(self):
        from app.services.document_cancellation import Cancellation, cancel_document

        fields = ("cgst", "sgst", "igst", "gst_amount", "gst_rate")
        cases = ([(field, "1.25") for field in fields] +
                 [("gst_amount", "invalid"), ("gst_rate", " 0.000e0 "), ("cgst", None)])
        documents = {}
        with self.engine.begin() as conn:
            for kind in ("invoice", "purchase"):
                for field, value in cases:
                    identity = uuid4()
                    documents[kind, field, value] = identity
                    line = json.dumps([{"description": "Service", field: value}])
                    params = {"id": identity, "company": self.company, "store": self.store, "party": self.party,
                              "number": identity.hex, "lines": line}
                    if kind == "invoice":
                        params["data"] = json.dumps({"lines": [{"description": "Service", field: value}]})
                        conn.execute(text("""insert into invoices
                            (id,company_id,store_id,customer_party_id,invoice_number,invoice_date,
                             subtotal,gst_total,total,document_data)
                            values(:id,:company,:store,:party,:number,current_date,100,0,100,cast(:data as jsonb))"""),
                            params)
                    else:
                        conn.execute(text("""insert into purchases
                            (id,company_id,store_id,vendor_party_id,purchase_date,subtotal,gst_total,total,
                             receipt_type,line_items)
                            values(:id,:company,:store,:party,current_date,100,0,100,'SERVICE',cast(:lines as jsonb))"""),
                            params)
        self.activate_sales_policy()
        payable, expense = uuid4(), uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into gl_accounts(id,company_id,code,name,account_type)
                values(:ap,:company,'AP','Payable','liability'),(:exp,:company,'EXP','Expense','expense')"""),
                {"ap": payable, "exp": expense, "company": self.company})
            conn.execute(text("""insert into purchase_gl_policies
                (company_id,payable_account_id,expense_account_id,reviewed_by,active)
                values(:company,:ap,:exp,:owner,true)"""),
                {"company": self.company, "ap": payable, "exp": expense, "owner": self.owner})
        for (kind, field, value), identity in documents.items():
            with self.subTest(kind=kind, field=field, value=value):
                if value in (" 0.000e0 ", None):
                    with self.session() as db:
                        result = cancel_document(db, str(self.company), kind, str(identity),
                                                 Cancellation(reason="Cancel"), commit=False)
                        self.assertEqual(result["status"], "CANCELLED")
                    continue
                with self.session() as db:
                    writes = []
                    connection = db.connection()
                    def observe(conn, cursor, statement, parameters, context, executemany):
                        if statement.lstrip().lower().startswith(("insert ", "update ", "delete ")):
                            writes.append(statement)
                    event.listen(connection, "before_cursor_execute", observe)
                    try:
                        with self.assertRaises(HTTPException) as error:
                            cancel_document(db, str(self.company), kind, str(identity),
                                            Cancellation(reason="Cancel"), commit=False)
                    finally:
                        event.remove(connection, "before_cursor_execute", observe)
                    self.assertEqual(error.exception.status_code, 422)
                    self.assertIn("Goods or taxable", error.exception.detail)
                    self.assertEqual(writes, [])
                    table = "invoices" if kind == "invoice" else "purchases"
                    self.assertEqual(db.execute(text(f"select status from {table} where id=:id"),
                                                {"id": identity}).scalar_one(), "POSTED")

    def test_line_only_tax_keeps_legacy_cancellation_without_policy(self):
        from app.services.document_cancellation import Cancellation, cancel_document

        invoice, purchase, invalid_invoice, invalid_purchase = (uuid4() for _ in range(4))
        with self.engine.begin() as conn:
            conn.execute(text("""insert into invoices
                (id,company_id,store_id,customer_party_id,invoice_number,invoice_date,
                 subtotal,gst_total,total,document_data)
                values(:id,:company,:store,:party,:number,current_date,100,0,100,cast(:data as jsonb))"""),
                {"id": invoice, "company": self.company, "store": self.store, "party": self.party,
                 "number": invoice.hex, "data": json.dumps({"lines": [{"cgst": "9"}]})})
            conn.execute(text("""insert into purchases
                (id,company_id,store_id,vendor_party_id,purchase_date,subtotal,gst_total,total,receipt_type,line_items)
                values(:id,:company,:store,:party,current_date,100,0,100,'SERVICE',cast(:lines as jsonb))"""),
                {"id": purchase, "company": self.company, "store": self.store, "party": self.party,
                 "lines": json.dumps([{"gst_amount": "18"}])})
            conn.execute(text("""insert into invoices
                (id,company_id,store_id,customer_party_id,invoice_number,invoice_date,
                 subtotal,gst_total,total,document_data)
                values(:id,:company,:store,:party,:number,current_date,100,0,100,cast(:data as jsonb))"""),
                {"id": invalid_invoice, "company": self.company, "store": self.store, "party": self.party,
                 "number": invalid_invoice.hex, "data": json.dumps({"lines": [{"cgst": "invalid"}]})})
            conn.execute(text("""insert into purchases
                (id,company_id,store_id,vendor_party_id,purchase_date,subtotal,gst_total,total,receipt_type,line_items)
                values(:id,:company,:store,:party,current_date,100,0,100,'SERVICE',cast(:lines as jsonb))"""),
                {"id": invalid_purchase, "company": self.company, "store": self.store, "party": self.party,
                 "lines": json.dumps([{"gst_amount": "invalid"}])})
        for kind, identity in (("invoice", invoice), ("purchase", purchase),
                               ("invoice", invalid_invoice), ("purchase", invalid_purchase)):
            with self.subTest(kind=kind), self.session() as db:
                result = cancel_document(db, str(self.company), kind, str(identity),
                                         Cancellation(reason="Legacy cancel"), commit=False)
                self.assertEqual(result["status"], "CANCELLED")
                self.assertEqual(db.execute(text("select count(*) from gl_vouchers where company_id=:company"),
                                            {"company": self.company}).scalar_one(), 0)

    def test_return_waits_for_policy_activation_then_rechecks(self):
        from app.services.document_cancellation import Cancellation, cancel_document

        invoice, document, ar, revenue, payable, expense = (uuid4() for _ in range(6))
        with self.engine.begin() as conn:
            conn.execute(text("""insert into invoices
                (id,company_id,store_id,customer_party_id,invoice_number,invoice_date,subtotal,gst_total,total,document_data)
                values(:id,:company,:store,:party,:number,current_date,100,0,100,cast(:data as jsonb))"""),
                {"id": invoice, "company": self.company, "store": self.store, "party": self.party,
                 "number": invoice.hex, "data": json.dumps({"lines": [{"cgst": "9"}]})})
            conn.execute(text("""insert into purchases
                (id,company_id,store_id,vendor_party_id,purchase_date,subtotal,gst_total,total,receipt_type,line_items)
                values(:id,:company,:store,:party,current_date,100,0,100,'SERVICE',cast(:lines as jsonb))"""),
                {"id": document, "company": self.company, "store": self.store, "party": self.party,
                 "lines": json.dumps([{"gst_amount": "18"}])})
            conn.execute(text("""insert into gl_accounts(id,company_id,code,name,account_type)
                values(:ar,:company,'AR','AR','asset'),(:rev,:company,'REV','Revenue','income'),
                       (:ap,:company,'AP','AP','liability'),(:exp,:company,'EXP','Expense','expense')"""),
                {"ar": ar, "rev": revenue, "ap": payable, "exp": expense, "company": self.company})
        policies = (
            ("invoice", invoice, """insert into sales_gl_policies
                (company_id,receivable_account_id,revenue_account_id,reviewed_by,service_only,zero_tax_only,active)
                values(:company,:ar,:rev,:owner,true,true,true)"""),
            ("purchase", document, """insert into purchase_gl_policies
                (company_id,payable_account_id,expense_account_id,reviewed_by,active)
                values(:company,:ap,:exp,:owner,true)"""),
        )
        for kind, identity, statement in policies:
            with self.subTest(kind=kind):
                started = Event()
                def cancel():
                    with self.session() as db:
                        started.set()
                        cancel_document(db, str(self.company), kind, str(identity),
                                        Cancellation(reason="Cancel"), commit=False)
                with ThreadPoolExecutor(max_workers=1) as pool:
                    with self.engine.begin() as conn:
                        conn.execute(text(statement), {"company": self.company, "owner": self.owner,
                                     "ar": ar, "rev": revenue, "ap": payable, "exp": expense})
                        future = pool.submit(cancel)
                        self.assertTrue(started.wait(5))
                        with self.assertRaises(FutureTimeout):
                            future.result(timeout=0.25)
                    with self.assertRaises(HTTPException) as error:
                        future.result(timeout=10)
                    self.assertEqual(error.exception.status_code, 422)
        with self.session() as db:
            self.assertEqual(db.execute(text("select status from invoices where id=:id"),
                                        {"id": invoice}).scalar_one(), "POSTED")
            self.assertEqual(db.execute(text("select status from purchases where id=:id"),
                                        {"id": document}).scalar_one(), "POSTED")
            self.assertEqual(db.execute(text("select count(*) from gl_vouchers where company_id=:company"),
                                        {"company": self.company}).scalar_one(), 0)
