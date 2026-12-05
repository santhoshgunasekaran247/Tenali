"""Verify GST migration refuses existing reserved voucher sources."""
import os
import unittest
from uuid import uuid4

from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

import test_089_reviewer_proof_gate_owned_postgres as proof_support
import test_borrowing_gl_review_postgres as fixture


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the owned PostgreSQL runner")
class GstCollisionTests(unittest.TestCase):
    revision_target = "093_test_opening_balances"
    setUpClass = classmethod(proof_support.ReviewerGateTests.setUpClass.__func__)
    tearDownClass = classmethod(proof_support.ReviewerGateTests.tearDownClass.__func__)
    setUp = fixture.BorrowingGLReviewPostgresTests.setUp

    def test_reserved_sources_block_upgrade_without_changing_revision(self):
        config = Config(str(fixture.ROOT / "api" / "alembic.ini"))
        config.set_main_option("script_location", str(fixture.ROOT / "api" / "alembic"))
        for source in ("test_sales_gst_invoice", "test_sales_gst_cancellation"):
            with self.subTest(source=source):
                with self.engine.begin() as conn:
                    voucher = conn.execute(text("""insert into gl_vouchers
                        (company_id,voucher_date,description,source_type,source_id,payload_hash)
                        values(:company,'2026-01-01','Existing unrelated source',:source,:id,:hash)
                        returning id"""), {"company": self.company, "source": source,
                                          "id": str(uuid4()), "hash": "a" * 64}).scalar_one()
                with self.assertRaises(DBAPIError):
                    command.upgrade(config, "094_test_gst_service")
                with self.engine.begin() as conn:
                    self.assertEqual(conn.execute(text("select version_num from alembic_version")).scalar_one(),
                                     "093_test_opening_balances")
                    self.assertIsNone(conn.execute(text(
                        "select to_regclass('public.test_sales_gst_links')")).scalar_one())
                    conn.execute(text("update gl_vouchers set source_type='unrelated' where id=:id"),
                                 {"id": voucher})
