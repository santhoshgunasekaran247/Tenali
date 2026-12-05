"""Verify revision 093 preserves existing ledger vouchers."""
from datetime import date
import os
import unittest
from uuid import uuid4

from alembic import command
from alembic.config import Config
from sqlalchemy import text

import test_089_reviewer_proof_gate_owned_postgres as proof_support
import test_borrowing_gl_review_postgres as fixture


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the owned PostgreSQL runner")
class OpeningUpgradeTests(unittest.TestCase):
    revision_target = "092_sales_gst_mapping_review"
    setUpClass = classmethod(proof_support.ReviewerGateTests.setUpClass.__func__)
    tearDownClass = classmethod(proof_support.ReviewerGateTests.tearDownClass.__func__)
    setUp = fixture.BorrowingGLReviewPostgresTests.setUp

    def test_existing_voucher_replays_after_upgrade(self):
        from app.schemas.general_ledger import VoucherCreate
        from app.services import general_ledger

        payload = VoucherCreate(
            voucher_date=date(2026, 1, 1), description="Existing journal",
            source_type="manual", source_id=str(uuid4()),
            lines=[{"account_id": self.asset, "debit": "12.34"},
                   {"account_id": self.liability, "credit": "12.34"}])
        with fixture.BorrowingGLReviewPostgresTests.session(self) as db:
            first = general_ledger.post_voucher(db, self.company, payload)
        config = Config(str(fixture.ROOT / "api" / "alembic.ini"))
        config.set_main_option("script_location", str(fixture.ROOT / "api" / "alembic"))
        command.upgrade(config, "093_test_opening_balances")
        with fixture.BorrowingGLReviewPostgresTests.session(self) as db:
            retry = general_ledger.post_voucher(db, self.company, payload)
            self.assertEqual((retry["id"], retry["replayed"]), (first["id"], True))
            second = general_ledger.post_voucher(db, self.company, payload.model_copy(
                update={"source_id": str(uuid4())}))
            self.assertFalse(second["replayed"])
        with self.engine.connect() as conn:
            self.assertEqual(conn.execute(text("select version_num from alembic_version")).scalar_one(),
                             "093_test_opening_balances")
            self.assertEqual(conn.execute(text("select count(*) from gl_vouchers where company_id=:c"),
                                          {"c": self.company}).scalar_one(), 2)
