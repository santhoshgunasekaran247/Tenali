"""Ordinary order operations without access to stored provider credentials."""
import os
import unittest

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

import test_borrowing_gl_review_postgres as support
import test_online_order_accounting_owned_postgres as online


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the owned PostgreSQL runner")
class OrderCredentialScopeTests(unittest.TestCase):
    revision_target = "086_legacy_return_fence"
    session = support.BorrowingGLReviewPostgresTests.session
    setUpClass = classmethod(support.BorrowingGLReviewPostgresTests.setUpClass.__func__)
    tearDownClass = classmethod(support.BorrowingGLReviewPostgresTests.tearDownClass.__func__)
    setUp = online.OnlineOrderAccountingTests.setUp
    order = online.OnlineOrderAccountingTests.order
    fulfil = online.OnlineOrderAccountingTests.fulfil
    state = online.OnlineOrderAccountingTests.state
    activate_sales_policy = online.OnlineOrderAccountingTests.activate_sales_policy

    def restrict_order_reads(self):
        with self.engine.begin() as conn:
            columns = conn.execute(text("""select string_agg(quote_ident(attname), ',')
                from pg_attribute where attrelid='shop_orders'::regclass
                and attnum > 0 and not attisdropped and attname <> 'credentials'""")).scalar_one()
            conn.execute(text("revoke select on shop_orders from tenali_runtime"))
            conn.execute(text(f"grant select ({columns}) on shop_orders to tenali_runtime"))

        def restore():
            with self.engine.begin() as conn:
                conn.execute(text(f"revoke select ({columns}) on shop_orders from tenali_runtime"))
                conn.execute(text("grant select on shop_orders to tenali_runtime"))

        self.addCleanup(restore)

    def test_scoped_order_read_excludes_credentials_and_preserves_lock_and_tenant(self):
        from app.services.shop_orders_service import _order

        order = self.order("cod")
        with self.engine.begin() as conn:
            conn.execute(text("update shop_orders set credentials='synthetic ciphertext' where id=:id"),
                         {"id": order})
        self.restrict_order_reads()
        with self.session() as db:
            self.assertFalse(db.execute(text("""select has_column_privilege(current_user,
                'shop_orders','credentials','select')""")).scalar_one())
            result = _order(db, str(self.company), str(order))
            self.assertEqual(result["shopper_id"], self.shopper)
            self.assertNotIn("credentials", result)
            with self.engine.begin() as contender:
                contender.execute(text("set local lock_timeout='200ms'"))
                with self.assertRaises(DBAPIError) as locked:
                    contender.execute(text("update shop_orders set status='cancelled' where id=:id"),
                                      {"id": order})
                self.assertEqual(locked.exception.orig.sqlstate, "55P03")
        with self.session() as db, self.assertRaises(HTTPException) as error:
            _order(db, str(self.other), str(order))
        self.assertEqual(error.exception.status_code, 404)
        with self.session(company=self.other) as db, self.assertRaises(HTTPException) as error:
            _order(db, str(self.company), str(order))
        self.assertEqual(error.exception.status_code, 404)
        with self.assertRaises(DBAPIError):
            with self.session() as db:
                db.execute(text("select credentials from shop_orders where id=:id"), {"id": order})

    def test_cancellation_without_credential_read(self):
        self.restrict_order_reads()
        online.OnlineOrderAccountingTests.test_uninvoiced_cod_and_pickup_cancel_without_money_or_stock_posting(self)

    def test_dispatch_pickup_and_invoice_guards_without_credential_read(self):
        self.restrict_order_reads()
        online.OnlineOrderAccountingTests.test_cod_dispatch_and_pickup_collection_cancel_via_invoice(self)

    def test_stock_failure_still_moves_orders_to_review(self):
        self.restrict_order_reads()
        online.OnlineOrderAccountingTests.test_insufficient_stock_moves_both_orders_to_review_without_posting(self)

    def test_cod_remittance_and_cancellation_without_credential_read(self):
        self.restrict_order_reads()
        online.OnlineOrderAccountingTests.test_cod_remittance_then_cancellation_creates_pending_refund_once(self)

    def test_existing_sales_fence_still_rejects_unavailable_integration(self):
        self.restrict_order_reads()
        online.OnlineOrderAccountingTests.test_unavailable_sales_integration_cannot_bypass_active_policy(self)
