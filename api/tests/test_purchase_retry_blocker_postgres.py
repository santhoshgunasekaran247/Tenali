"""Older schemas must fail closed until purchase retry integrity is installed."""
import os
import unittest
from datetime import date
from unittest.mock import patch
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.orm import Session

from purchase_gl_test_support import prepare_database
import test_purchase_gst_gate_postgres as fixture


@unittest.skipUnless(os.environ.get("PURCHASE_GL_TEST_DATABASE_URL"), "Use the isolated purchase runner")
class PurchaseRetryBlockerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.engine = prepare_database(fixture.PurchaseGstGatePostgresTests.migrate)

    @classmethod
    def tearDownClass(cls):
        cls.engine.dispose()

    def setUp(self):
        fixture.PurchaseGstGatePostgresTests.setUp(self)
        with self.engine.begin() as db:
            db.execute(text("""insert into hsn_masters(company_id,code,description,gst_rate)
                values(:company,'9983','Service',0)"""), {"company": self.company})
        flags = patch.dict(os.environ, {"TENALI_PURCHASE_GL_ENABLED": "true",
                                       "TENALI_PURCHASE_GST_REVIEW_ENABLED": ""})
        flags.start()
        self.addCleanup(flags.stop)

    def session(self):
        db = Session(self.engine)
        db.info.update(tenant_context={"company_id": str(self.company), "user_id": str(self.owner), "role": "owner"},
                       tenali_managed_schema=True)
        db.execute(text("set local role tenali_runtime"))
        db.execute(text("""select set_config('app.tenant_id',:company,true),
            set_config('app.actor_user_id',:actor,true)"""),
            {"company": str(self.company), "actor": str(self.owner)})
        return db

    def payload(self, key, amount):
        from app.schemas.purchases import PurchaseCreate

        return PurchaseCreate(bill_number="SUP-PRBP-49", vendor_party_id=self.vendor, store_id=self.store,
            purchase_date=date(2026, 1, 1), receipt_type="SERVICE",
            purchase_gl_service_attestation=True, idempotency_key=key,
            lines=[{"description": "Consulting", "hsn": "9983", "quantity": "1", "rate": amount}])

    def test_unprotected_schema_rejects_reviewed_purchase_creation(self):
        from app.services.purchases_service import PurchasesService

        with self.session() as db:
            with self.assertRaises(HTTPException) as unavailable:
                PurchasesService(db).create_purchase(
                    str(self.company), self.payload(str(uuid4()), "100"), commit=False)
            self.assertEqual(unavailable.exception.status_code, 503)
            db.rollback()
        with self.engine.connect() as db:
            self.assertEqual(db.execute(text("select count(*) from purchases where company_id=:c"),
                                        {"c": self.company}).scalar_one(), 0)
