"""GST fail-closed checks against only the isolated runner-owned PostgreSQL cluster."""
from datetime import date
from decimal import Decimal
import json
import os
from pathlib import Path
import re
import unittest
from unittest.mock import patch
from uuid import uuid4

import dotenv
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session
from fastapi import HTTPException


ROOT = Path(__file__).resolve().parents[2]
RAW = os.environ.get("BORROWING_GL_TEST_URL")


@unittest.skipUnless(RAW, "Run with run_borrowing_gl_isolated.py")
class AgentGSTSafetyOwnedPostgresTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if RAW != os.environ.get("DATABASE_URL"):
            raise RuntimeError("DATABASE_URL must equal the runner-owned test URL")
        url = make_url(RAW)
        data = Path(os.environ.get("BORROWING_GL_TEST_DATA", "")).resolve()
        cluster = data.parent
        token = os.environ.get("BORROWING_GL_TEST_TOKEN", "")
        if (url.drivername != "postgresql+psycopg" or url.host != "127.0.0.1"
                or url.username != "borrowing_test" or not url.password
                or url.database != "borrowing_gl_test" or url.query
                or str(url.port) != os.environ.get("BORROWING_GL_TEST_PORT")
                or data.name != "data" or cluster.parent != ROOT
                or not re.fullmatch(r"\.borrowing-gl-test-[a-f0-9]{32}", cluster.name)
                or not re.fullmatch(r"[a-f0-9]{48}", token)
                or not (cluster / "owner.token").is_file()
                or (cluster / "owner.token").read_text(encoding="ascii") != token
                or any(name.upper().startswith("PG") for name in os.environ)):
            raise RuntimeError("Refusing a database not owned by the isolated runner")

        cls.dotenv_patch = patch.object(dotenv, "load_dotenv", return_value=False)
        cls.dotenv_patch.start()
        try:
            cls.engine = create_engine(
                url, connect_args={"hostaddr": "127.0.0.1", "sslmode": "disable",
                                   "options": "-cstatement_timeout=15000"})
            with cls.engine.connect() as conn:
                live = conn.execute(text("""select current_user, current_database(), host(inet_server_addr()),
                    inet_server_port(), current_setting('data_directory'), current_setting('server_version_num')""")).one()
                if (live[0] != "borrowing_test" or live[1] != "borrowing_gl_test"
                        or live[2] != "127.0.0.1" or live[3] != url.port
                        or Path(live[4]).resolve() != data
                        or not 170000 <= int(live[5]) < 180000):
                    raise RuntimeError("Connected PostgreSQL server does not match the owned test cluster")

            from alembic import command
            from alembic.config import Config
            cfg = Config(str(ROOT / "api" / "alembic.ini"))
            cfg.set_main_option("script_location", str(ROOT / "api" / "alembic"))
            if os.environ.get("DATABASE_URL") != RAW:
                raise RuntimeError("DATABASE_URL changed before migrations")
            command.upgrade(cfg, "085_inventory_runtime_fence")
            with cls.engine.connect() as conn:
                if conn.execute(text("select version_num from alembic_version")).scalar_one() != "085_inventory_runtime_fence":
                    raise RuntimeError("Unexpected migration revision")
            from schema_support import apply_purchase_retry_migration
            apply_purchase_retry_migration(cls.engine)
            with cls.engine.connect() as conn:
                if conn.execute(text("""select not rolsuper and not rolbypassrls and not rolcanlogin
                    from pg_roles where rolname='tenali_runtime'""")).scalar_one() is not True:
                    raise RuntimeError("Runtime database role is not restricted")

            from app.schemas.billing import InvoiceCreate, InvoiceLineCreate
            from app.schemas.purchases import PurchaseCreate
            from app.services.billing_service import BillingService
            from app.services.purchases_service import PurchasesService
            from app.services.sales_gl import policy_for_invoice
            from app.services.purchase_gl import policy_for_purchase
            cls.InvoiceCreate = InvoiceCreate
            cls.InvoiceLineCreate = InvoiceLineCreate
            cls.PurchaseCreate = PurchaseCreate
            cls.BillingService = BillingService
            cls.PurchasesService = PurchasesService
            cls.policy_for_invoice = staticmethod(policy_for_invoice)
            cls.policy_for_purchase = staticmethod(policy_for_purchase)
        except BaseException:
            if hasattr(cls, "engine"):
                cls.engine.dispose()
            cls.dotenv_patch.stop()
            raise

    @classmethod
    def tearDownClass(cls):
        cls.engine.dispose()
        cls.dotenv_patch.stop()

    def setUp(self):
        (self.company, self.other, self.owner, self.other_owner, self.customer, self.vendor,
         self.store, self.receivable, self.revenue, self.payable, self.expense) = (
            uuid4() for _ in range(11)
        )
        with self.engine.begin() as conn:
            conn.execute(text("""insert into companies(id,company_name,address,gst_registered,invoice_settings,prices_include_gst)
                values(:c,'GST tenant','Address',true,'{}',false),(:o,'Other tenant','Address',true,'{}',false)"""),
                {"c": self.company, "o": self.other})
            for company, user, label in ((self.company, self.owner, "owner"), (self.other, self.other_owner, "other")):
                conn.execute(text("""insert into tenant_users(id,company_id,email,display_name,password_hash)
                    values(:u,:c,:email,:label,'test-hash')"""),
                    {"u": user, "c": company, "email": f"{user}@example.invalid", "label": label})
                conn.execute(text("""insert into tenant_memberships(company_id,user_id,role,is_active)
                    values(:c,:u,'owner',true)"""), {"c": company, "u": user})
            conn.execute(text("""insert into parties(id,company_id,legal_name,party_type,is_active)
                values(:customer,:c,'Customer','customer',true),(:vendor,:c,'Vendor','vendor',true)"""),
                {"customer": self.customer, "vendor": self.vendor, "c": self.company})
            conn.execute(text("""insert into stores(id,company_id,code,invoice_code,name,kind,holds_stock,is_default)
                values(:s,:c,'MAIN','01','Main','offline',true,true)"""),
                {"s": self.store, "c": self.company})
            conn.execute(text("""insert into gl_accounts(id,company_id,code,name,account_type)
                values(:ar,:c,'AR','Receivable','asset'),(:rev,:c,'REV','Revenue','income'),
                      (:ap,:c,'AP','Payable','liability'),(:exp,:c,'EXP','Expense','expense')"""),
                {"ar": self.receivable, "rev": self.revenue, "ap": self.payable,
                 "exp": self.expense, "c": self.company})
            conn.execute(text("""insert into sales_gl_policies(company_id,receivable_account_id,revenue_account_id,
                    reviewed_by,service_only,zero_tax_only,active)
                values(:c,:ar,:rev,:u,true,true,true)"""),
                {"c": self.company, "ar": self.receivable, "rev": self.revenue, "u": self.owner})
            conn.execute(text("""insert into purchase_gl_policies(company_id,payable_account_id,expense_account_id,
                    reviewed_by,active)
                values(:c,:ap,:exp,:u,true)"""),
                {"c": self.company, "ap": self.payable, "exp": self.expense, "u": self.owner})
            conn.execute(text("""insert into hsn_masters(company_id,code,description,gst_rate,is_active)
                values(:c,'9983','Taxable service',18,true)"""), {"c": self.company})

    def session(self, company=None, actor=None):
        company = company or self.company
        actor = actor or (self.owner if company == self.company else self.other_owner)
        db = Session(self.engine)
        db.info.update(tenant_context={"company_id": str(company), "user_id": str(actor), "role": "owner"},
                       tenali_managed_schema=True)
        db.execute(text("set local role tenali_runtime"))
        db.execute(text("""select set_config('app.tenant_id',:company,true),
            set_config('app.actor_user_id',:actor,true)"""),
            {"company": str(company), "actor": str(actor)})
        return db

    def sales_payload(self, product_id=None):
        return self.InvoiceCreate(
            customer_party_id=self.customer, store_id=self.store, invoice_date=date(2026, 1, 1),
            idempotency_key=str(uuid4()), sales_gl_service_attestation=True,
            lines=[self.InvoiceLineCreate(product_id=product_id, description="Taxable item",
                                           hsn="9983", quantity=Decimal("1"), rate=Decimal("100"))])

    def purchase_payload(self, receipt_type="SERVICE", product_id=None):
        return self.PurchaseCreate(bill_number="SUP-AGSOP-156",
            vendor_party_id=self.vendor, store_id=self.store, purchase_date=date(2026, 1, 1),
            idempotency_key=str(uuid4()), receipt_type=receipt_type,
            purchase_gl_service_attestation=True,
            lines=[self.InvoiceLineCreate(product_id=product_id, description="Taxable item",
                                           hsn="9983", quantity=Decimal("1"), rate=Decimal("100"))])

    def assert_no_postings(self):
        with self.engine.connect() as conn:
            self.assertEqual(conn.execute(text("select count(*) from invoices where company_id=:c"),
                                          {"c": self.company}).scalar_one(), 0)
            self.assertEqual(conn.execute(text("select count(*) from purchases where company_id=:c"),
                                          {"c": self.company}).scalar_one(), 0)
            self.assertEqual(conn.execute(text("select count(*) from gl_vouchers where company_id=:c"),
                                          {"c": self.company}).scalar_one(), 0)

    def test_taxed_sales_service_and_goods_are_rejected_without_vouchers(self):
        document = {"lines": [{"product_id": None, "variant_id": None, "taxable": "100.00",
                               "cgst": "9.00", "sgst": "9.00", "igst": "0.00"}],
                    "subtotal": "100.00", "gst_total": "18.00", "total": "118.00"}
        patches = (
            patch.dict(os.environ, {"TENALI_SALES_GL_ENABLED": "true"}),
            patch("app.services.billing_service.get_store",
                  return_value={"id": self.store, "fulfilment_store_id": None}),
            patch("app.services.billing_service.stock_store",
                  return_value={"id": self.store, "fulfilment_store_id": None}),
            patch("app.services.billing_service.resolve_product_lines"),
            patch("app.services.billing_service.build_invoice_document", return_value=document),
            patch("app.services.billing_service.book_stock"),
        )
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], \
             patch.object(self.BillingService, "_new_invoice_number", return_value=str(uuid4())):
            for product in (None, uuid4()):
                with self.subTest(goods=product is not None):
                    db = self.session()
                    try:
                        with self.assertRaises(HTTPException) as error:
                            self.BillingService(db).create_invoice(str(self.company), self.sales_payload(product))
                        self.assertEqual(error.exception.status_code, 422)
                        self.assertIn("Stock and product sales" if product else "Taxed sales",
                                      error.exception.detail)
                        db.rollback()
                    finally:
                        db.close()
        self.assert_no_postings()

    def test_taxable_purchases_and_goods_are_rejected_atomically(self):
        with patch.dict(os.environ, {"TENALI_PURCHASE_GL_ENABLED": "true",
                                     "TENALI_PURCHASE_GST_REVIEW_ENABLED": ""}):
            for receipt_type, product in (("SERVICE", None), ("PRODUCT", uuid4())):
                with self.subTest(receipt_type=receipt_type):
                    db = self.session()
                    try:
                        with self.assertRaises(HTTPException) as error:
                            self.PurchasesService(db).create_purchase(
                                str(self.company), self.purchase_payload(receipt_type, product))
                        self.assertEqual(error.exception.status_code, 422)
                        self.assertIn("Final service purchase amounts" if receipt_type == "SERVICE"
                                      else "reviewed, itemized", error.exception.detail)
                        db.rollback()
                    finally:
                        db.close()
        self.assert_no_postings()

    def test_gl_policy_cannot_be_used_across_tenant_scope(self):
        with patch.dict(os.environ, {"TENALI_SALES_GL_ENABLED": "true",
                                     "TENALI_PURCHASE_GL_ENABLED": "true"}):
            db = self.session(self.other)
            try:
                self.assertEqual(db.execute(text("select count(*) from sales_gl_policies where company_id=:c"),
                                            {"c": self.company}).scalar_one(), 0)
                self.assertEqual(db.execute(text("select count(*) from purchase_gl_policies where company_id=:c"),
                                            {"c": self.company}).scalar_one(), 0)
                with self.assertRaises(HTTPException) as error:
                    self.policy_for_invoice(db, self.company)
                self.assertEqual(error.exception.status_code, 403)
            finally:
                db.rollback()
                db.close()
            db = self.session(self.other)
            try:
                with self.assertRaises(HTTPException) as error:
                    self.policy_for_purchase(db, self.company, self.purchase_payload())
                self.assertEqual(error.exception.status_code, 403)
            finally:
                db.rollback()
                db.close()
        self.assert_no_postings()

    def assert_direct_attachment_rejected(self, kind, gst_total, line):
        source_id, voucher_id, marker_id = uuid4(), uuid4(), uuid4()
        table = "invoices" if kind == "sales" else "purchases"
        debit = self.receivable if kind == "sales" else self.expense
        credit = self.revenue if kind == "sales" else self.payable
        total = Decimal("100") + Decimal(gst_total)
        params = {"c": self.company, "id": source_id, "voucher": voucher_id,
                  "party": self.customer if kind == "sales" else self.vendor,
                  "u": self.owner, "gst": gst_total, "total": total,
                  "data": json.dumps({"lines": [line]} if kind == "sales" else [line])}
        db = self.session()
        try:
            # A valid unrelated write proves the failure aborts the whole transaction.
            db.execute(text("""insert into gl_accounts(id,company_id,code,name,account_type)
                values(:id,:c,:code,'Rollback marker','asset')"""),
                {"id": marker_id, "c": self.company, "code": marker_id.hex})
            if kind == "sales":
                db.execute(text("""insert into invoices(id,company_id,customer_party_id,invoice_number,
                    invoice_date,subtotal,gst_total,total,status,collection_status,amount_received,document_data)
                    values(:id,:c,:party,:number,'2026-01-01',100,:gst,:total,'POSTED','UNPAID',0,
                           cast(:data as jsonb))"""), {**params, "number": source_id.hex})
            else:
                db.execute(text("""insert into purchases(id,company_id,vendor_party_id,purchase_date,
                    subtotal,gst_total,total,amount_paid,payment_status,receipt_type,receipt_status,status,
                    purchase_gl_service_attested,purchase_gl_reviewed_by,line_items)
                    values(:id,:c,:party,'2026-01-01',100,:gst,:total,0,'UNPAID','SERVICE','PENDING','POSTED',
                           true,:u,cast(:data as jsonb))"""), params)
            db.execute(text("""insert into gl_vouchers(id,company_id,voucher_date,description,source_type,
                    source_id,payload_hash)
                values(:voucher,:c,'2026-01-01','Direct attachment GST safety test',:source_type,:source_id,:hash)"""),
                {**params, "source_type": "sales_invoice" if kind == "sales" else "purchase_service",
                 "source_id": str(source_id), "hash": "0" * 64})
            db.execute(text("""insert into gl_lines(company_id,voucher_id,line_no,account_id,debit,credit)
                values(:c,:voucher,1,:debit,:total,0),(:c,:voucher,2,:credit,0,:total)"""),
                {**params, "debit": debit, "credit": credit})
            db.execute(text("update gl_vouchers set posted=true where id=:voucher"), params)
            if kind == "sales":
                db.execute(text("""update invoices set sales_gl_voucher_id=:voucher,sales_gl_service_attested=true
                    where id=:id and company_id=:c"""), params)
            else:
                db.execute(text("""update purchases set purchase_gl_voucher_id=:voucher
                    where id=:id and company_id=:c"""), params)
            self.assertEqual(db.execute(text("""select count(*),sum(debit),sum(credit) from gl_lines
                where voucher_id=:voucher"""), params).one(), (2, total, total))
            self.assertTrue(db.execute(text("select posted from gl_vouchers where id=:voucher"), params).scalar_one())
            with self.assertRaises(DBAPIError) as error:
                db.commit()
            self.assertIn("Invalid service invoice ledger linkage" if kind == "sales"
                          else "Invalid reviewed service purchase ledger linkage", str(error.exception))
            db.rollback()
        finally:
            db.close()
        with self.engine.connect() as observer:
            for query, value in (
                (f"select count(*) from {table} where id=:id", source_id),
                ("select count(*) from gl_vouchers where id=:id", voucher_id),
                ("select count(*) from gl_lines where voucher_id=:id", voucher_id),
                ("select count(*) from gl_accounts where id=:id", marker_id),
            ):
                self.assertEqual(observer.execute(text(query), {"id": value}).scalar_one(), 0)

    def test_direct_sql_taxable_sales_attachment_rolls_back_entire_transaction(self):
        base = {"product_id": None, "variant_id": None, "taxable": "100.00",
                "cgst": "0.00", "sgst": "0.00", "igst": "0.00"}
        for component in ("header", "cgst", "sgst", "igst"):
            with self.subTest(component=component):
                line = dict(base)
                if component != "header":
                    line[component] = "9.00"
                self.assert_direct_attachment_rejected(
                    "sales", "18.00" if component == "header" else "0.00", line)
        self.assert_no_postings()

    def test_direct_sql_taxable_purchase_attachment_rolls_back_entire_transaction(self):
        base = {"product_id": None, "variant_id": None, "quantity": "1", "rate": "100.00",
                "taxable": "100.00", "gst_rate": "0", "gst_amount": "0.00"}
        for component in ("header", "gst_rate", "gst_amount"):
            with self.subTest(component=component):
                line = dict(base)
                if component != "header":
                    line[component] = "18.00"
                self.assert_direct_attachment_rejected(
                    "purchase", "18.00" if component == "header" else "0.00", line)
        self.assert_no_postings()

    def test_direct_sql_zero_tax_goods_attachment_rolls_back_entire_transaction(self):
        sales_line = {"product_id": str(uuid4()), "variant_id": None, "taxable": "100.00",
                      "cgst": "0.00", "sgst": "0.00", "igst": "0.00"}
        purchase_line = {"product_id": str(uuid4()), "variant_id": None, "quantity": "1",
                         "rate": "100.00", "taxable": "100.00", "gst_rate": "0", "gst_amount": "0.00"}
        for kind, line in (("sales", sales_line), ("purchase", purchase_line)):
            with self.subTest(kind=kind):
                self.assert_direct_attachment_rejected(kind, "0.00", line)
        self.assert_no_postings()


if __name__ == "__main__":
    unittest.main()
