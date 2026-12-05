"""Verify the opening migration rejects pre-existing reserved voucher sources."""
from datetime import date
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
class OpeningCollisionTests(unittest.TestCase):
    revision_target = "092_sales_gst_mapping_review"
    setUpClass = classmethod(proof_support.ReviewerGateTests.setUpClass.__func__)
    tearDownClass = classmethod(proof_support.ReviewerGateTests.tearDownClass.__func__)
    setUp = fixture.BorrowingGLReviewPostgresTests.setUp

    def test_reserved_existing_source_blocks_upgrade_without_changing_revision(self):
        from app.schemas.general_ledger import VoucherCreate
        from app.services import general_ledger

        with fixture.BorrowingGLReviewPostgresTests.session(self) as db:
            general_ledger.post_voucher(db, self.company, VoucherCreate(
                voucher_date=date(2026, 1, 1), description="Existing unrelated source",
                source_type="test_opening_balance", source_id=str(uuid4()),
                lines=[{"account_id": self.asset, "debit": "1"},
                       {"account_id": self.liability, "credit": "1"}]))
        config = Config(str(fixture.ROOT / "api" / "alembic.ini"))
        config.set_main_option("script_location", str(fixture.ROOT / "api" / "alembic"))
        with self.assertRaises(DBAPIError):
            command.upgrade(config, "093_test_opening_balances")
        with self.engine.connect() as conn:
            self.assertEqual(conn.execute(text("select version_num from alembic_version")).scalar_one(),
                             "092_sales_gst_mapping_review")
            self.assertIsNone(conn.execute(text("select to_regclass('public.test_opening_balances')")).scalar_one())
            self.assertEqual(conn.execute(text("select count(*) from gl_vouchers where company_id=:c"),
                                          {"c": self.company}).scalar_one(), 1)
