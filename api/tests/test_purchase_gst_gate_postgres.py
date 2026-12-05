"""GST must remain blocked even through direct runtime database writes."""
import os
import unittest
from datetime import date
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from purchase_gl_test_support import prepare_database


@unittest.skipUnless(os.environ.get("PURCHASE_GL_TEST_DATABASE_URL"), "Use the isolated purchase runner")
class PurchaseGstGatePostgresTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.engine = prepare_database(cls.migrate)

    @staticmethod
    def migrate(engine):
        from alembic import command
        from alembic.config import Config
        from purchase_gl_test_support import ROOT

        config = Config(str(ROOT / "api" / "alembic.ini"))
        config.set_main_option("script_location", str(ROOT / "api" / "alembic"))
        command.upgrade(config, "084_purchase_gl_payments")
        with engine.connect() as db:
            assert db.execute(text("select version_num from alembic_version")).scalar_one() == "084_purchase_gl_payments"

    @classmethod
    def tearDownClass(cls):
        cls.engine.dispose()

    def setUp(self):
        self.company, self.owner, self.staff, self.vendor, self.store, self.ap, self.expense, self.tax = [uuid4() for _ in range(8)]
        with self.engine.begin() as db:
            db.execute(text("insert into companies(id,company_name) values(:c,'GST gate')"), {"c": self.company})
            for user, role in ((self.owner, "owner"), (self.staff, "staff")):
                db.execute(text("""insert into tenant_users(id,company_id,email,display_name,password_hash)
                    values(:u,:c,:email,'Test','test')"""),
                    {"u": user, "c": self.company, "email": f"{user}@example.invalid"})
                db.execute(text("insert into tenant_memberships(company_id,user_id,role) values(:c,:u,:role)"),
                           {"c": self.company, "u": user, "role": role})
            db.execute(text("insert into parties(id,company_id,legal_name,party_type) values(:v,:c,'Vendor','vendor')"),
                       {"v": self.vendor, "c": self.company})
            db.execute(text("""insert into stores(id,company_id,code,name,kind,holds_stock,is_default)
                values(:s,:c,'MAIN','Main','offline',true,true)"""), {"s": self.store, "c": self.company})
            db.execute(text("""insert into gl_accounts(id,company_id,code,name,account_type) values
                (:ap,:c,'AP','Payable','liability'),(:expense,:c,'EXP','Expense','expense'),
                (:tax,:c,'GST','Input tax','asset')"""),
                {"ap": self.ap, "expense": self.expense, "tax": self.tax, "c": self.company})
            db.execute(text("""insert into purchase_gl_policies(company_id,payable_account_id,expense_account_id,reviewed_by,active)
                values(:c,:ap,:expense,:owner,true)"""),
                {"c": self.company, "ap": self.ap, "expense": self.expense, "owner": self.owner})

    def test_taxed_source_and_balanced_voucher_rejected_even_with_forged_reviewer(self):
        from app.schemas.general_ledger import VoucherCreate
        from app.services import general_ledger

        for forged in (False, True):
            with self.subTest(forged=forged), Session(self.engine) as db, self.assertRaises(DBAPIError) as error:
                actor = self.staff if forged else self.owner
                db.info["tenant_context"] = {"company_id": str(self.company), "user_id": str(actor), "role": "staff" if forged else "owner"}
                db.execute(text("set local role tenali_runtime"))
                db.execute(text("""select set_config('app.tenant_id',:company,true),
                    set_config('app.actor_user_id',:actor,true)"""),
                    {"company": str(self.company), "actor": str(self.owner)})
                if forged:
                    self.assertTrue(db.execute(text("select purchase_gl_reviewer_allowed(:c,:u)"),
                                               {"c": self.company, "u": self.owner}).scalar_one())
                purchase = db.execute(text("""insert into purchases(company_id,store_id,vendor_party_id,purchase_date,
                    subtotal,gst_total,total,receipt_type,purchase_gl_service_attested,purchase_gl_reviewed_by,
                    gst_review,line_items) values(:c,:store,:vendor,'2026-01-01',100,18,118,'SERVICE',true,:owner,
                    '{"treatment":"recoverable_input_tax","cgst":"9","sgst":"9","igst":"0"}',
                    '[{"quantity":"1","rate":"100","taxable":"100","gst_rate":"18","gst_amount":"18"}]')
                    returning id"""), {"c": self.company, "store": self.store, "vendor": self.vendor, "owner": self.owner}).scalar_one()
                voucher = general_ledger.post_voucher(db, str(self.company), VoucherCreate(
                    voucher_date=date(2026, 1, 1), description="Taxed service attempt",
                    source_type="purchase_service", source_id=str(purchase),
                    lines=[{"account_id": self.expense, "debit": "100"},
                           {"account_id": self.tax, "debit": "18"},
                           {"account_id": self.ap, "credit": "118"}]))
                db.execute(text("update purchases set purchase_gl_voucher_id=:v where id=:p"),
                           {"v": voucher["id"], "p": purchase})
                db.commit()
            self.assertIn("Invalid reviewed service purchase", str(error.exception))
        with self.engine.connect() as db:
            self.assertEqual(db.execute(text("select count(*) from purchases where company_id=:c"),
                                        {"c": self.company}).scalar_one(), 0)
            self.assertEqual(db.execute(text("select count(*) from gl_vouchers where company_id=:c"),
                                        {"c": self.company}).scalar_one(), 0)
