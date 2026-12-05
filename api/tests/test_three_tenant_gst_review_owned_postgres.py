"""GST review metadata only, on three tenants in an owned test cluster."""
import csv
from datetime import date
from decimal import Decimal
from io import StringIO
import json
import os
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import text

import test_borrowing_gl_review_postgres as support


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the isolated PostgreSQL runner")
class ThreeTenantGstReviewOwnedPostgresTests(unittest.TestCase):
    revision_target = "085_inventory_runtime_fence"
    session = support.BorrowingGLReviewPostgresTests.session

    @classmethod
    def setUpClass(cls):
        support.BorrowingGLReviewPostgresTests.setUpClass.__func__(cls)

    @classmethod
    def tearDownClass(cls):
        support.BorrowingGLReviewPostgresTests.tearDownClass.__func__(cls)

    def setUp(self):
        support.BorrowingGLReviewPostgresTests.setUp(self)
        third, second_owner, third_owner, third_party = uuid4(), uuid4(), uuid4(), uuid4()
        self.tenants = [
            {"company": self.company, "owner": self.owner, "party": self.party,
             "rate": "18",
             "review": {"treatment": "recoverable_input_tax", "cgst": "9", "sgst": "9", "igst": "0"}},
            {"company": self.other, "owner": second_owner, "party": self.other_party,
             "rate": "12",
             "review": {"treatment": "nonrecoverable_cost", "cgst": "0", "sgst": "0", "igst": "12"}},
            {"company": third, "owner": third_owner, "party": third_party,
             "rate": "5",
             "review": {"treatment": "recoverable_input_tax", "cgst": "2.51", "sgst": "2.49", "igst": "0"}},
        ]
        with self.engine.begin() as conn:
            conn.execute(text("insert into companies(id,company_name) values(:id,'GST review tenant')"), {"id": third})
            conn.execute(text("""insert into parties(id,company_id,party_type,legal_name)
                values(:id,:company,'vendor','Synthetic vendor')"""), {"id": third_party, "company": third})
            for item in self.tenants:
                company, owner = item["company"], item["owner"]
                if company != self.company:
                    conn.execute(text("""insert into tenant_users(id,company_id,email,display_name,password_hash)
                        values(:id,:company,:email,'Synthetic owner','test')"""),
                        {"id": owner, "company": company, "email": f"{owner}@example.invalid"})
                    conn.execute(text("""insert into tenant_memberships(company_id,user_id,role,is_active)
                        values(:company,:owner,'owner',true)"""), {"company": company, "owner": owner})
                    conn.execute(text("""insert into stores(company_id,code,name,kind,holds_stock,is_default)
                        values(:company,'MAIN','Main','offline',true,true)"""), {"company": company})
                conn.execute(text("""insert into hsn_masters(company_id,code,description,gst_rate)
                    values(:company,'9983','Synthetic taxable service',:rate)"""),
                    {"company": company, "rate": item["rate"]})

    def test_explicit_tax_components_are_scoped_and_not_posted_to_gl(self):
        from app.schemas.purchases import PurchaseCreate
        from app.services.purchases_service import PurchasesService

        with patch.dict(os.environ, {"TENALI_PURCHASE_GST_REVIEW_ENABLED": "true",
                                     "TENALI_PURCHASE_GL_ENABLED": ""}):
            for item in self.tenants:
                with self.session(item["company"], item["owner"]) as db:
                    purchase = PurchasesService(db).create_purchase(str(item["company"]), PurchaseCreate(
                        vendor_party_id=item["party"], purchase_date=date(2026, 1, 1),
                        receipt_type="SERVICE", gst_review=item["review"], bill_number="SYNTHETIC-SERVICE-1",
                        lines=[{"description": "Synthetic service", "hsn": "9983", "quantity": "1", "rate": "100"}]),
                        commit=False)
                    item["purchase"] = purchase["id"]
                    self.assertEqual(Decimal(purchase["gst_total"]), Decimal(item["rate"]))
                    self.assertEqual(Decimal(purchase["line_items"][0]["gst_rate"]), Decimal(item["rate"]))
                    self.assertEqual(purchase["gst_review"]["treatment"], item["review"]["treatment"])
            for item in self.tenants:
                with self.session(item["company"], item["owner"]) as db:
                    row = db.execute(text("select gst_review from purchases where id=:id"),
                                     {"id": item["purchase"]}).scalar_one()
                    self.assertEqual(row, item["review"])
                    exported = list(csv.DictReader(StringIO(
                        PurchasesService(db).export_purchase_register_csv(str(item["company"]), all_dates=True))))
                    self.assertEqual(len(exported), 1)
                    self.assertEqual(exported[0]["supply_type"], "USER_ENTERED_COMPONENTS")
                    for component in ("cgst", "sgst", "igst"):
                        self.assertEqual(Decimal(exported[0][component]), Decimal(item["review"][component]))
                    self.assertEqual(db.execute(text("select count(*) from gl_vouchers")).scalar_one(), 0)
                    for other in self.tenants:
                        if other is not item:
                            self.assertEqual(db.execute(text("select count(*) from purchases where id=:id"),
                                                        {"id": other["purchase"]}).scalar_one(), 0)
                    with self.assertRaises(HTTPException) as error:
                        PurchasesService(db).create_purchase(str(item["company"]), PurchaseCreate(
                            vendor_party_id=item["party"], purchase_date=date(2026, 1, 2), receipt_type="SERVICE",
                            gst_review={**item["review"], "igst": "0.01"}, bill_number="SYNTHETIC-SERVICE-2",
                            lines=[{"description": "Synthetic service", "hsn": "9983", "quantity": "1", "rate": "100"}]),
                            commit=False)
                    self.assertEqual(error.exception.status_code, 422)
                    self.assertEqual(db.execute(text("select count(*) from purchases")).scalar_one(), 1)

    def test_register_rejects_mismatched_stored_reviews_for_three_tenants(self):
        from app.services.purchases_service import PurchasesService

        with patch.dict(os.environ, {"TENALI_PURCHASE_GST_REVIEW_ENABLED": "true"}):
            for index, item in enumerate(self.tenants):
                purchase = uuid4()
                with self.engine.begin() as conn:
                    conn.execute(text("update companies set gst_registered=:registered where id=:company"),
                                 {"company": item["company"], "registered": index != 2})
                    conn.execute(text("""insert into purchases
                        (id,company_id,vendor_party_id,bill_number,purchase_date,subtotal,gst_total,total,receipt_type,gst_review)
                        values(:id,:company,:vendor,:bill,'2026-01-01',100,:gst,100+cast(:gst as numeric),
                               'SERVICE',cast(:review as jsonb))"""),
                        {"id": purchase, "company": item["company"], "vendor": item["party"],
                         "bill": f"SYNTHETIC-{index}", "gst": item["rate"], "review": json.dumps(item["review"])})
                with self.session(item["company"], item["owner"]) as db:
                    [row] = list(csv.DictReader(StringIO(
                        PurchasesService(db).export_purchase_register_csv(str(item["company"]), all_dates=True))))
                    self.assertEqual(row["bill_number"], f"SYNTHETIC-{index}")
                    self.assertEqual(sum(Decimal(row[name]) for name in ("cgst", "sgst", "igst")), Decimal(item["rate"]))
                changed = {**item["review"], "cgst": "1.00"}
                with self.engine.begin() as conn:
                    conn.execute(text("update purchases set gst_review=cast(:review as jsonb) where id=:id"),
                                 {"id": purchase, "review": json.dumps(changed)})
                with self.session(item["company"], item["owner"]) as db:
                    with self.assertRaises(HTTPException) as error:
                        PurchasesService(db).export_purchase_register_csv(str(item["company"]), all_dates=True)
                    self.assertEqual(error.exception.status_code, 422)
                    self.assertIn(f"SYNTHETIC-{index}", error.exception.detail)

    def test_entered_gst_register_keeps_unclassified_bills_separate_per_tenant(self):
        from app.schemas.purchases import PurchaseCreate
        from app.services.purchases_service import PurchasesService

        with patch.dict(os.environ, {"TENALI_PURCHASE_GST_REVIEW_ENABLED": "true",
                                     "TENALI_PURCHASE_GL_ENABLED": ""}):
            for item in self.tenants:
                with self.session(item["company"], item["owner"]) as db:
                    service = PurchasesService(db)
                    for bill, review in (("ENTERED", item["review"]), ("UNCLASSIFIED", None)):
                        service.create_purchase(str(item["company"]), PurchaseCreate(
                            vendor_party_id=item["party"], purchase_date=date(2026, 1, 1),
                            receipt_type="SERVICE", gst_review=review, bill_number=bill,
                            lines=[{"description": "Synthetic service", "hsn": "9983",
                                    "quantity": "1", "rate": "100"}]), commit=False)
            for item in self.tenants:
                with self.session(item["company"], item["owner"]) as db:
                    rows = list(csv.DictReader(StringIO(PurchasesService(db).export_purchase_register_csv(
                        str(item["company"]), all_dates=True, entered_gst_only=True))))
                    by_bill = {row["bill_number"]: row for row in rows}
                    self.assertEqual(set(by_bill), {"ENTERED", "UNCLASSIFIED"})
                    entered, unclassified = by_bill["ENTERED"], by_bill["UNCLASSIFIED"]
                    self.assertEqual(entered["gst_treatment"], item["review"]["treatment"])
                    for component in ("cgst", "sgst", "igst"):
                        self.assertEqual(Decimal(entered[component]), Decimal(item["review"][component]))
                        self.assertEqual(unclassified[component], "")
                    self.assertEqual(unclassified["supply_type"], "UNCLASSIFIED")
                    self.assertEqual(unclassified["gst_treatment"], "")
