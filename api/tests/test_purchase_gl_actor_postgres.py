"""Verify service-purchase reviewer identity on a disposable PostgreSQL cluster."""
import os
import unittest
from datetime import date
from unittest.mock import patch
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

import test_mixed_gl_postgres as support


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the isolated PostgreSQL runner")
class PurchaseGLActorPostgresTests(unittest.TestCase):
    session = support.MixedGLPostgresTests.session

    @classmethod
    def setUpClass(cls):
        support.MixedGLPostgresTests.setUpClass.__func__(cls)
        try:
            from alembic import command
            from alembic.config import Config
            root = support.borrowing_tests.support.ROOT
            cfg = Config(str(root / "api" / "alembic.ini"))
            cfg.set_main_option("script_location", str(root / "api" / "alembic"))
            if os.environ.get("DATABASE_URL") != os.environ.get("BORROWING_GL_TEST_URL"):
                raise RuntimeError("DATABASE_URL changed before migration")
            command.upgrade(cfg, "082_purchase_gl_reviewer_actor")
        except BaseException:
            support.MixedGLPostgresTests.tearDownClass.__func__(cls)
            raise

    @classmethod
    def tearDownClass(cls):
        support.MixedGLPostgresTests.tearDownClass.__func__(cls)

    def setUp(self):
        support.MixedGLPostgresTests.setUp(self)

    def test_staff_cannot_claim_owner_as_purchase_reviewer(self):
        with self.session(actor=self.owner) as db:
            self.assertTrue(db.execute(text("select purchase_gl_reviewer_allowed(:company,:actor)"),
                {"company": self.company, "actor": self.owner}).scalar_one())
        with self.session(actor=self.staff, role="staff") as db:
            self.assertFalse(db.execute(text("select purchase_gl_reviewer_allowed(:company,:actor)"),
                {"company": self.company, "actor": self.owner}).scalar_one())

    def test_purchase_guard_rejects_spoof_but_allows_owner_posting(self):
        from app.schemas.purchases import PurchaseCreate
        from app.services.purchases_service import PurchasesService
        payable, expense = uuid4(), uuid4()
        with self.engine.begin() as db:
            store = db.execute(text("select id from stores where company_id=:company"),
                               {"company": self.company}).scalar_one()
            db.execute(text("""insert into gl_accounts(id,company_id,code,name,account_type) values
                (:payable,:company,'AP','Payable','liability'),(:expense,:company,'EXP','Expense','expense')"""),
                {"payable": payable, "expense": expense, "company": self.company})
            db.execute(text("""insert into purchase_gl_policies(company_id,payable_account_id,expense_account_id,reviewed_by,active)
                values(:company,:payable,:expense,:owner,true)"""),
                {"company": self.company, "payable": payable, "expense": expense, "owner": self.owner})
            db.execute(text("insert into hsn_masters(company_id,code,description,gst_rate) values(:company,'9983','Service',0)"),
                       {"company": self.company})
        with self.assertRaises(DBAPIError) as error:
            with self.session(actor=self.staff, role="staff") as db:
                db.execute(text("""insert into purchases(company_id,vendor_party_id,purchase_date,subtotal,total,receipt_type,
                    purchase_gl_service_attested,purchase_gl_reviewed_by,line_items)
                    values(:company,:vendor,'2026-01-02',10,10,'SERVICE',true,:owner,
                    '[{"quantity":"1","rate":"10","taxable":"10","gst_amount":"0","gst_rate":"0"}]')"""),
                    {"company": self.company, "vendor": self.party, "owner": self.owner})
        self.assertIn("requires tenant owner or administrator review", str(error.exception))
        with patch.dict(os.environ, {"TENALI_PURCHASE_GL_ENABLED": "true", "TENALI_PURCHASE_GST_REVIEW_ENABLED": ""}):
            with self.session() as db:
                result = PurchasesService(db).create_purchase(str(self.company), PurchaseCreate(bill_number="SUP-PGAP-74",
                    vendor_party_id=self.party, store_id=store, purchase_date=date(2026, 1, 2),
                    receipt_type="SERVICE", purchase_gl_service_attestation=True, idempotency_key=str(uuid4()),
                    lines=[{"description": "Service", "hsn": "9983", "quantity": "1", "rate": "10"}]),
                    commit=False)
                self.assertIsNotNone(result["purchase_gl_voucher_id"])


if __name__ == "__main__":
    unittest.main()
