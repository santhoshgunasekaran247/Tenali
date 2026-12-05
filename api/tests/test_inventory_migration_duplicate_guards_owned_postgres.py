"""Migrations must refuse ambiguous predecessor definitions on an owned cluster."""
import os
import unittest

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

import test_borrowing_gl_review_postgres as support


class DuplicateGuardUpgrade:
    setUpClass = classmethod(support.BorrowingGLReviewPostgresTests.setUpClass.__func__)
    tearDownClass = classmethod(support.BorrowingGLReviewPostgresTests.tearDownClass.__func__)

    def test_duplicate_fragments_refuse_upgrade_atomically(self):
        from alembic import command
        from alembic.config import Config

        cfg = Config(str(support.ROOT / "api" / "alembic.ini"))
        cfg.set_main_option("script_location", str(support.ROOT / "api" / "alembic"))
        for function, needle in self.fragments:
            with self.subTest(function=function):
                with self.engine.begin() as conn:
                    original = conn.execute(text("select pg_get_functiondef(cast(:name as regprocedure))"),
                                            {"name": f"public.{function}()"}).scalar_one()
                    self.assertEqual(original.count(needle), 1)
                    modified = original.replace(needle, needle + "\n-- duplicate predecessor: " + needle + "\n", 1)
                    conn.exec_driver_sql(modified.replace("%", "%%"))
                    predecessors = {name: conn.execute(text("select pg_get_functiondef(cast(:name as regprocedure))"),
                        {"name": f"public.{name}()"}).scalar_one() for name, _ in self.fragments}
                try:
                    with self.assertRaises(DBAPIError) as error:
                        command.upgrade(cfg, self.next_revision)
                    self.assertIn("Unexpected inventory", str(error.exception))
                    with self.engine.connect() as conn:
                        self.assertEqual(conn.execute(text("select version_num from alembic_version")).scalar_one(),
                                         self.revision_target)
                        self.assertIsNone(conn.execute(text("select to_regclass(:name)"),
                                                       {"name": self.created_table}).scalar_one())
                        for name, _ in self.fragments:
                            self.assertEqual(conn.execute(text("select pg_get_functiondef(cast(:name as regprocedure))"),
                                {"name": f"public.{name}()"}).scalar_one(), predecessors[name])
                finally:
                    with self.engine.begin() as conn:
                        conn.exec_driver_sql(original.replace("%", "%%"))


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the isolated PostgreSQL runner")
class AReceiptDuplicateGuards(DuplicateGuardUpgrade, unittest.TestCase):
    revision_target = "103_inventory_definer_fence"
    next_revision = "104_test_inventory_receipt"
    created_table = "public.test_inventory_receipt_reviews"
    fragments = (
        ("test_inventory_writer_statement", "and not public.test_inventory_transfer_authorized(tenant) then"),
        ("test_inventory_transfer_row_guard",
         "transfer_id := nullif(current_setting('app.test_inventory_transfer_id',true),'')::uuid;"),
        ("test_inventory_ledger_row", "account := public.test_inventory_fenced_account(tenant);"),
    )


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the isolated PostgreSQL runner")
class BGoodsDuplicateGuards(DuplicateGuardUpgrade, unittest.TestCase):
    revision_target = "107_test_gst_partial_refunds"
    next_revision = "108_test_goods_sale_posting"
    created_table = "public.test_goods_sales_posting_allowlist"
    fragments = (
        ("test_inventory_writer_statement", "and not public.test_inventory_receipt_authorized(tenant) then"),
        ("test_inventory_transfer_row_guard", "if public.test_inventory_receipt_authorized(tenant) then"),
        ("test_inventory_ledger_row", "if public.test_inventory_receipt_authorized(tenant) and TG_TABLE_NAME"),
    )
