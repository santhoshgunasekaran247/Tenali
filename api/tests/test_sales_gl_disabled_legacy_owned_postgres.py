"""Verify disabled sales posting before the sales-policy migration."""
import os
import unittest
from unittest.mock import patch
from uuid import uuid4

from sqlalchemy import text

import test_borrowing_gl_review_postgres as support


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the isolated PostgreSQL runner")
class LegacySalesInvoiceTests(unittest.TestCase):
    revision_target = "073_cash_gl_mapping"
    session = support.BorrowingGLReviewPostgresTests.session

    @classmethod
    def setUpClass(cls):
        support.BorrowingGLReviewPostgresTests.setUpClass.__func__(cls)

    @classmethod
    def tearDownClass(cls):
        support.BorrowingGLReviewPostgresTests.tearDownClass.__func__(cls)

    def setUp(self):
        support.BorrowingGLReviewPostgresTests.setUp(self)

    def test_unattested_invoice_works_before_sales_policy_migration(self):
        from app.schemas.billing import InvoiceCreate, InvoiceLineCreate
        from app.services.billing_service import BillingService
        with self.engine.begin() as conn:
            store = conn.execute(text("select id from stores where company_id=:company and is_default"),
                                 {"company": self.company}).scalar_one()
            conn.execute(text("update companies set gst_registered=false,address='Seller' where id=:company"),
                         {"company": self.company})
            self.assertIsNone(conn.execute(text("select to_regclass('sales_gl_policies')")).scalar())
        payload = InvoiceCreate(customer_party_id=self.party, store_id=store, billing_address="Buyer",
            place_of_supply="29 - Karnataka", idempotency_key=str(uuid4()),
            lines=[InvoiceLineCreate(description="Synthetic service", quantity=1, rate=10)])
        with patch.dict(os.environ, {"TENALI_SALES_GL_ENABLED": "false"}):
            with self.session() as db:
                invoice = BillingService(db).create_invoice(str(self.company), payload, commit=False)
                self.assertIsNotNone(invoice["id"])
            with self.session() as db:
                self.assertEqual(db.execute(text("select count(*) from invoices where company_id=:company"),
                                            {"company": self.company}).scalar_one(), 1)
