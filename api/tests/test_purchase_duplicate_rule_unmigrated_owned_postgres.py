"""The purchase duplicate rule must still work on a database without the guard migration."""
from datetime import date
import os
import unittest
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import text

import test_borrowing_gl_review_postgres as support


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the owned PostgreSQL runner")
class PurchaseRuleWithoutGuardTests(unittest.TestCase):
    revision_target = "069_ai_upload_limit"
    session = support.BorrowingGLReviewPostgresTests.session
    setUpClass = classmethod(support.BorrowingGLReviewPostgresTests.setUpClass.__func__)
    tearDownClass = classmethod(support.BorrowingGLReviewPostgresTests.tearDownClass.__func__)

    def setUp(self):
        self.company, self.owner, self.party = uuid4(), uuid4(), uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("insert into companies(id,company_name) values(:c,'Unmigrated tenant')"),
                         {"c": self.company})
            conn.execute(text("""insert into tenant_users(id,company_id,email,display_name,password_hash)
                values(:u,:c,:email,'Owner','test')"""),
                {"u": self.owner, "c": self.company, "email": f"{self.owner}@example.invalid"})
            conn.execute(text("""insert into tenant_memberships(company_id,user_id,role,is_active)
                values(:c,:u,'owner',true)"""), {"c": self.company, "u": self.owner})
            conn.execute(text("""insert into parties(id,company_id,party_type,legal_name)
                values(:p,:c,'vendor','Vendor')"""), {"p": self.party, "c": self.company})
            conn.execute(text("""insert into stores(company_id,code,name,kind,holds_stock,is_default)
                values(:c,'MAIN','Main','offline',true,true)"""), {"c": self.company})

    def test_api_requires_number_and_rejects_duplicates_without_database_guard(self):
        from app.schemas.purchases import PurchaseCreate
        from app.services.purchases_service import PurchasesService

        def payload(**changes):
            values = dict(vendor_party_id=self.party, purchase_date=date(2026, 1, 1), bill_number="INV-1",
                          subtotal="10", receipt_type="SERVICE")
            values.update(changes)
            return PurchaseCreate(**values)

        with self.session() as db:
            self.assertFalse(db.execute(text("""select exists(select 1 from pg_trigger
                where tgname='purchase_duplicate_guard')""")).scalar_one())
            service = PurchasesService(db)
            with self.assertRaises(HTTPException) as missing:
                service.create_purchase(str(self.company), payload(bill_number=" "), commit=False)
            self.assertEqual(missing.exception.status_code, 422)
            service.create_purchase(str(self.company), payload(), commit=False)
            with self.assertRaises(HTTPException) as duplicate:
                service.create_purchase(str(self.company), payload(bill_number=" inv-1 "), commit=False)
            self.assertEqual(duplicate.exception.status_code, 409)
            service.create_purchase(str(self.company), payload(purchase_date=date(2026, 1, 2)), commit=False)
            self.assertEqual(db.execute(text("select count(*) from purchases where company_id=:c"),
                                        {"c": self.company}).scalar_one(), 2)
