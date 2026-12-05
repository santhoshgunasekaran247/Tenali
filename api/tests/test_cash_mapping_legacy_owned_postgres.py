"""Cash mapping compatibility before the borrowing ledger migration."""
import os
import unittest
from datetime import date
from unittest.mock import patch
from uuid import uuid4

from sqlalchemy import text

import test_borrowing_gl_review_postgres as support


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the isolated PostgreSQL runner")
class CashMappingLegacyOwnedPostgresTests(unittest.TestCase):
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

    def test_mapping_works_before_borrowing_activation_column_exists(self):
        from app.services import cash_gl

        account = uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into accounts(id,company_id,nickname,account_type)
                values(:id,:company,'Bank','bank')"""), {"id": account, "company": self.company})
            self.assertFalse(conn.execute(text("""select exists(select 1 from information_schema.columns
                where table_schema='public' and table_name='companies'
                  and column_name='borrowing_gl_active')""")).scalar_one())
        with patch.dict(os.environ, {"TENALI_GENERAL_LEDGER_ENABLED": "true", "TENALI_CASH_GL_ENABLED": "true"}):
            with self.session() as db:
                result = cash_gl.set_mapping(db, self.company, account, self.asset)
                self.assertEqual(result["ledger_account_id"], self.asset)
            with self.session() as db:
                self.assertEqual(db.execute(text("""select ledger_account_id from cash_gl_mappings
                    where company_id=:company and account_id=:account"""),
                    {"company": self.company, "account": account}).scalar_one(), self.asset)

    def test_source_coverage_includes_unlinked_rows_before_integration_columns_exist(self):
        from app.services import general_ledger_interface

        account = uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into accounts(id,company_id,nickname,account_type)
                values(:id,:company,'Bank','bank')"""), {"id": account, "company": self.company})
            conn.execute(text("""insert into stores(company_id,code,name,kind,holds_stock,is_default)
                values(:company,'MAIN','Main','offline',true,true)"""), {"company": self.other})
            for company, party in ((self.company, self.party), (self.other, self.other_party)):
                store = conn.execute(text("select id from stores where company_id=:company and is_default"),
                                     {"company": company}).scalar_one()
                for day in (date(2026, 1, 1), date(2026, 2, 1)):
                    conn.execute(text("""insert into invoices(company_id,store_id,invoice_number,customer_party_id,invoice_date)
                        values(:company,:store,:number,:party,:day)"""),
                        {"company": company, "store": store, "number": str(uuid4()), "party": party, "day": day})
                    conn.execute(text("""insert into purchases(company_id,store_id,vendor_party_id,purchase_date)
                        values(:company,:store,:party,:day)"""),
                        {"company": company, "store": store, "party": party, "day": day})
            conn.execute(text("""insert into account_transactions(company_id,to_account_id,amount,transaction_date)
                values(:company,:account,10,'2026-01-01')"""), {"company": self.company, "account": account})
        with self.session() as db:
            result = general_ledger_interface.source_coverage(db, str(self.company), date(2026, 1, 15))
            self.assertEqual({row["source"]: (row["total"], row["linked_to_posted_voucher"],
                                              row["without_direct_posted_link"]) for row in result["items"]},
                             {"sales_invoices": (1, 0, 1), "purchases": (1, 0, 1),
                              "account_transactions": (1, 0, 1)})
            self.assertIn("not historical status", result["limitation"])
