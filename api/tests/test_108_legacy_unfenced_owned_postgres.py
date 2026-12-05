"""Default-off, unfenced legacy operations after the global revision 108 triggers."""
from datetime import date
from decimal import Decimal
import os
import unittest
from unittest.mock import patch
from uuid import uuid4

from sqlalchemy import text

import test_borrowing_gl_review_postgres as support


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the isolated PostgreSQL runner")
class LegacyUnfencedAt108(unittest.TestCase):
    revision_target = "108_test_goods_sale_posting"
    setUpClass = classmethod(support.BorrowingGLReviewPostgresTests.setUpClass.__func__)
    tearDownClass = classmethod(support.BorrowingGLReviewPostgresTests.tearDownClass.__func__)
    setUp = support.BorrowingGLReviewPostgresTests.setUp
    session = support.BorrowingGLReviewPostgresTests.session

    def test_legacy_goods_sale_collection_and_cancellation(self):
        from app.schemas.billing import InvoiceCreate, InvoiceLineCreate
        from app.schemas.collections import ReceivablePaymentCreate
        from app.schemas.inventory import StockAdjustment
        from app.services.billing_service import BillingService
        from app.services.collections_service import CollectionsService
        from app.services.document_cancellation import Cancellation, cancel_document
        from app.services.inventory_service import InventoryService

        product, bank = uuid4(), uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("update companies set gst_registered=false,address='Seller' where id=:company"),
                         {"company": self.company})
            store = conn.execute(text("select id from stores where company_id=:company and is_default"),
                                 {"company": self.company}).scalar_one()
            conn.execute(text("""insert into products(id,company_id,portal_product_id,name)
                values(:id,:company,:portal,'Legacy stock')"""),
                {"id": product, "company": self.company, "portal": str(uuid4())})
            conn.execute(text("""insert into accounts(id,company_id,nickname,account_type)
                values(:id,:company,'Bank','bank')"""), {"id": bank, "company": self.company})
            self.assertEqual(conn.execute(text("""select count(*) from test_inventory_writer_fences
                where company_id=:company"""), {"company": self.company}).scalar_one(), 0)
        flags = {"TENALI_GENERAL_LEDGER_ENABLED": "", "TENALI_SALES_GL_ENABLED": "",
                 "TENALI_CASH_GL_ENABLED": "", "TENALI_SALES_COLLECTION_GL_ENABLED": "",
                 "TENALI_TEST_GOODS_SALES_POSTING_ENABLED": ""}
        with patch.dict(os.environ, flags):
            with self.session() as db:
                InventoryService(db, str(self.company)).adjust_stock(str(product),
                    StockAdjustment(direction="IN", quantity=Decimal("3"), notes="Legacy opening"), commit=False)
            with self.session() as db:
                invoice = BillingService(db).create_invoice(str(self.company), InvoiceCreate(
                    customer_party_id=self.party, store_id=store, stock_store_id=store, billing_address="Buyer",
                    place_of_supply="29 - Karnataka", idempotency_key="legacy-sale-108",
                    lines=[InvoiceLineCreate(product_id=product, description="Legacy stock", quantity=1, rate=10)]),
                    commit=False)
            with self.session() as db:
                receivable = db.execute(text("select id from receivables where company_id=:company and invoice_id=:invoice"),
                    {"company": self.company, "invoice": invoice["id"]}).scalar_one()
                payment = CollectionsService(db).collect_receivable(str(receivable), str(self.company),
                    ReceivablePaymentCreate(amount=Decimal("2"), account_id=bank, payment_mode="bank",
                        idempotency_key="legacy-payment-108", payment_date=date.today()), commit=False)
                self.assertIsNotNone(payment["id"])
            with self.session() as db:
                result = cancel_document(db, str(self.company), "invoice", str(invoice["id"]),
                    Cancellation(reason="Legacy cancellation", reverse_payments=True), commit=False)
                self.assertEqual(result["status"], "CANCELLED")
            with self.session() as db:
                stock = db.execute(text("""select quantity from stock_balances where company_id=:company
                    and store_id=:store and product_id=:product"""),
                    {"company": self.company, "store": store, "product": product}).scalar_one()
                self.assertEqual(stock, Decimal("3"))
                self.assertEqual(db.execute(text("select count(*) from test_goods_sales_links where company_id=:company"),
                    {"company": self.company}).scalar_one(), 0)

    def test_unrelated_balanced_voucher_with_runtime_role(self):
        with self.session() as db:
            voucher = db.execute(text("""insert into gl_vouchers
                (company_id,voucher_date,description,source_type,source_id,payload_hash)
                values(:company,current_date,'Unrelated journal','legacy_test',:source,repeat('a',64))
                returning id"""), {"company": self.company, "source": str(uuid4())}).scalar_one()
            db.execute(text("""insert into gl_lines(company_id,voucher_id,line_no,account_id,debit,credit)
                values(:company,:voucher,1,:asset,10,0),(:company,:voucher,2,:liability,0,10)"""),
                {"company": self.company, "voucher": voucher, "asset": self.asset, "liability": self.liability})
            db.execute(text("update gl_vouchers set posted=true where company_id=:company and id=:voucher"),
                       {"company": self.company, "voucher": voucher})
        with self.session() as db:
            self.assertTrue(db.execute(text("select posted from gl_vouchers where id=:id"), {"id": voucher}).scalar_one())
