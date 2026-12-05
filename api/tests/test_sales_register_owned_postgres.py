"""Sales-register GST evidence checks on a disposable PostgreSQL cluster."""
import csv
from datetime import date
from io import StringIO
import json
import os
import unittest
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import text

import test_borrowing_gl_review_postgres as support


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the isolated PostgreSQL runner")
class SalesRegisterPostgresTests(unittest.TestCase):
    revision_target = "086_legacy_return_fence"
    session = support.BorrowingGLReviewPostgresTests.session
    setUp = support.BorrowingGLReviewPostgresTests.setUp

    @classmethod
    def setUpClass(cls):
        support.BorrowingGLReviewPostgresTests.setUpClass.__func__(cls)

    @classmethod
    def tearDownClass(cls):
        support.BorrowingGLReviewPostgresTests.tearDownClass.__func__(cls)

    def test_registered_and_unregistered_tenants_reconcile_and_reject_bad_evidence(self):
        from app.services.billing_service import BillingService

        third, third_user, third_party, other_user = [uuid4() for _ in range(4)]
        with self.engine.begin() as conn:
            conn.execute(text("insert into companies(id,company_name,gst_registered) values(:id,'Third',false)"),
                         {"id": third})
            conn.execute(text("update companies set gst_registered=true where id in (:first,:second)"),
                         {"first": self.company, "second": self.other})
            for company, user in ((self.other, other_user), (third, third_user)):
                conn.execute(text("""insert into tenant_users(id,company_id,email,display_name,password_hash)
                    values(:id,:company,:email,'Test owner','test')"""),
                    {"id": user, "company": company, "email": f"{user}@example.invalid"})
                conn.execute(text("""insert into tenant_memberships(company_id,user_id,role,is_active)
                    values(:company,:user,'owner',true)"""), {"company": company, "user": user})
                conn.execute(text("""insert into stores(company_id,code,name,kind,holds_stock,is_default)
                    values(:company,'MAIN','Main','offline',true,true)"""), {"company": company})
            conn.execute(text("""insert into parties(id,company_id,party_type,legal_name)
                values(:id,:company,'customer','Third customer')"""), {"id": third_party, "company": third})
        scenarios = (
            (self.company, self.owner, self.party, ("9.00", "9.00", "0.00")),
            (self.other, other_user, self.other_party, ("0.00", "0.00", "18.00")),
            (third, third_user, third_party, ("0.00", "0.00", "0.00")),
        )
        for index, (company, owner, party, values) in enumerate(scenarios):
            invoice = uuid4()
            gst = "0.00" if index == 2 else "18.00"
            document = {"interstate": index == 1, "lines": [dict(zip(("cgst", "sgst", "igst"), values))]}
            with self.engine.begin() as conn:
                conn.execute(text("""insert into invoices
                    (id,company_id,invoice_number,customer_party_id,invoice_date,subtotal,gst_total,total,document_data)
                    values(:id,:company,:number,:party,:day,100,:gst,100+cast(:gst as numeric),cast(:doc as jsonb))"""),
                    {"id": invoice, "company": company, "number": f"TEST-{index}", "party": party,
                     "day": date(2026, 1, 1), "gst": gst, "doc": json.dumps(document)})
            with self.session(company, owner) as db:
                [record] = list(csv.DictReader(StringIO(BillingService(db).export_sales_register_csv(
                    str(company), all_time=True))))
                self.assertEqual((record["cgst"], record["sgst"], record["igst"]), values)
                self.assertEqual(record["invoice_number"], f"TEST-{index}")
            if index != 2:
                document["lines"][0]["cgst" if index == 0 else "igst"] = "1.00"
                with self.engine.begin() as conn:
                    conn.execute(text("update invoices set document_data=cast(:doc as jsonb) where id=:id"),
                                 {"id": invoice, "doc": json.dumps(document)})
                with self.session(company, owner) as db, self.assertRaises(HTTPException) as error:
                    BillingService(db).export_sales_register_csv(str(company), all_time=True)
                self.assertEqual(error.exception.status_code, 422)
                self.assertIn(f"TEST-{index}", error.exception.detail)
