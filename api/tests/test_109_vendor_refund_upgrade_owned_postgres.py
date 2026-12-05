"""Verify revision 109 refuses unexpected predecessor function definitions."""
import importlib.util
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

import test_098_purchase_gst_payments_owned_postgres as prior


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the owned PostgreSQL runner")
class TestVendorRefundUpgradeGuard(unittest.TestCase):
    revision_target = "108_test_goods_sale_posting"
    setUpClass = classmethod(prior.TestPurchaseGstPayments.setUpClass.__func__)
    tearDownClass = classmethod(prior.TestPurchaseGstPayments.tearDownClass.__func__)

    def test_changed_or_duplicate_predecessor_fragment_aborts_without_partial_schema(self):
        path = Path(__file__).resolve().parents[1] / "alembic" / "versions" / "109_test_vendor_refund_review.py"
        spec = importlib.util.spec_from_file_location("vendor_refund_109_test", path)
        migration = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(migration)
        cases = (
            ("public.test_purchase_gst_immutable()",
             "and (p.reversed_at is null or t.id is null or t.transaction_date>NEW.cancelled_at)",
             "Unexpected purchase GST cancellation guard definition"),
            ("public.test_purchase_gst_payment_assert_purchase(uuid,uuid)",
             "(p.status='CANCELLED' and paid<>0)",
             "Unexpected purchase GST payment assertion definition"),
        )
        for signature, needle, message in cases:
            for mode in ("changed", "duplicate"):
                with self.subTest(signature=signature, mode=mode), self.engine.connect() as conn:
                    transaction = conn.begin()
                    try:
                        definition = conn.execute(text("select pg_get_functiondef(cast(:signature as regprocedure))"),
                                                  {"signature": signature}).scalar_one()
                        self.assertEqual(definition.count(needle), 1)
                        replacement = needle + "\n-- " + needle + "\n" if mode == "duplicate" else needle.replace("p.", "p .", 1)
                        conn.execute(text(definition.replace(needle, replacement, 1)))
                        with self.assertRaises(DBAPIError) as error, conn.begin_nested():
                            with patch.object(migration.op, "execute", side_effect=lambda sql: conn.execute(text(sql))):
                                migration.upgrade()
                        self.assertIn(message, str(error.exception))
                        self.assertIsNone(conn.execute(text("select to_regclass('public.test_vendor_refund_receivables')")).scalar_one())
                    finally:
                        transaction.rollback()
