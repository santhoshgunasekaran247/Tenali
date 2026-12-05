"""Verify the current fenced goods-invoice path fails closed on an owned cluster."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
import os
import unittest
from unittest.mock import patch

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

import test_102_inventory_transfer_valuation_owned_postgres as support


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the isolated PostgreSQL runner")
class GoodsSaleInventoryBlockerTests(unittest.TestCase):
    revision_target = "105_test_gst_refunds"
    setUpClass = classmethod(support.InventoryTransferValuationOwnedPostgresTests.setUpClass.__func__)
    tearDownClass = classmethod(support.InventoryTransferValuationOwnedPostgresTests.tearDownClass.__func__)
    setUp = support.InventoryTransferValuationOwnedPostgresTests.setUp
    session = support.InventoryTransferValuationOwnedPostgresTests.session
    product = support.InventoryTransferValuationOwnedPostgresTests.product
    create_review = support.InventoryTransferValuationOwnedPostgresTests.create_review
    insert_session = support.InventoryTransferValuationOwnedPostgresTests.insert_session
    proof = support.InventoryTransferValuationOwnedPostgresTests.proof
    set_proof = support.InventoryTransferValuationOwnedPostgresTests.set_proof
    allowlist = support.InventoryTransferValuationOwnedPostgresTests.allowlist
    fence = support.InventoryTransferValuationOwnedPostgresTests.fence
    _opening_voucher = support.InventoryTransferValuationOwnedPostgresTests._opening_voucher
    _stock = support.InventoryTransferValuationOwnedPostgresTests._stock
    _value = support.InventoryTransferValuationOwnedPostgresTests._value

    def test_concurrent_invoice_retries_cannot_bypass_fence_or_leave_partial_sale(self):
        from app.schemas.billing import InvoiceCreate, InvoiceLineCreate
        from app.services.billing_service import BillingService

        with self.engine.begin() as conn:
            conn.execute(text("""update companies set address='Test seller',gst_registered=false
                where id=:company"""), {"company": self.company})
            conn.execute(text("update parties set address='Test buyer' where id=:party"), {"party": self.party})
        payload = InvoiceCreate(
            idempotency_key="fenced-goods-sale-test",
            customer_party_id=self.party,
            invoice_date=self.day,
            place_of_supply="01 - Test",
            lines=[InvoiceLineCreate(product_id=self.product_id, description="Test goods", quantity="1", rate="10")],
        )
        barrier = Barrier(2, timeout=15)

        def attempt():
            with self.session() as db:
                barrier.wait()
                try:
                    BillingService(db).create_invoice(str(self.company), payload)
                except DBAPIError as error:
                    self.assertIn("quarantined", str(error).lower())
                    raise

        with patch.dict(os.environ, {"TENALI_SALES_GL_ENABLED": "false"}):
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = [pool.submit(attempt) for _ in range(2)]
                for future in results:
                    with self.assertRaises(DBAPIError):
                        future.result(timeout=30)

        with self.engine.connect() as conn:
            for table, clause in (
                ("invoices", ""),
                ("posting_requests", "and operation='invoice'"),
                ("stock_movements", "and reference_type='invoice'"),
                ("inventory_valuation_requests", "and source_type='invoice'"),
                ("gl_vouchers", "and source_type='sales_invoice'"),
            ):
                count = conn.execute(text(f"select count(*) from {table} where company_id=:company {clause}"),
                                     {"company": self.company}).scalar_one()
                self.assertEqual(count, 0, table)
        self.assertEqual(self._stock(self.source_store), 3)
        with self.session() as db:
            self.assertEqual(self._value(db, self.source_store), (3, 10))
