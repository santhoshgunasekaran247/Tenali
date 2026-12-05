"""Source coverage against the first ledger migration on an owned cluster."""
from datetime import date
import os
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from sqlalchemy import text
from sqlalchemy.orm import Session

import test_borrowing_gl_review_postgres as support


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the isolated PostgreSQL runner")
class SourceCoverageLegacyOwnedPostgresTests(unittest.TestCase):
    revision_target = "070_general_ledger"
    session = support.BorrowingGLReviewPostgresTests.session

    @classmethod
    def setUpClass(cls):
        support.BorrowingGLReviewPostgresTests.setUpClass.__func__(cls)

    @classmethod
    def tearDownClass(cls):
        support.BorrowingGLReviewPostgresTests.tearDownClass.__func__(cls)

    def setUp(self):
        support.BorrowingGLReviewPostgresTests.setUp(self)

    def test_empty_ledger_without_integration_columns(self):
        from app.api.routes.general_ledger import get_source_coverage
        from app.services.general_ledger_interface import source_coverage

        with self.session() as db:
            self.assertFalse(db.execute(text("""select exists(select 1 from information_schema.columns
                where table_schema='public' and table_name='account_transactions'
                  and column_name='cash_gl_voucher_id')""")).scalar_one())
            result = source_coverage(db, str(self.company), date(2026, 1, 1))
            self.assertEqual({row["source"]: (row["total"], row["linked_to_posted_voucher"],
                                              row["without_direct_posted_link"]) for row in result["items"]},
                             {"sales_invoices": (0, 0, 0), "purchases": (0, 0, 0),
                              "account_transactions": (0, 0, 0)})
        identity = {"company_id": str(self.company), "user_id": str(self.owner), "role": "owner"}
        request = SimpleNamespace(state=SimpleNamespace(tenant=identity))
        with patch.dict(os.environ, {"TENALI_GENERAL_LEDGER_ENABLED": "true",
                                     "TENALI_GL_RECONCILIATION_ENABLED": "true"}):
            with Session(self.engine) as db:
                db.info.update(tenant_context=identity, tenali_managed_schema=True)
                result = get_source_coverage(date(2026, 1, 1), request, db)
                self.assertEqual(result["as_of"], "2026-01-01")
                self.assertEqual(len(result["items"]), 3)
                self.assertEqual(db.execute(text("show transaction_isolation")).scalar_one(), "read committed")
                self.assertEqual(db.execute(text("select current_user")).scalar_one(), "tenali_runtime")
