import os
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from fastapi import HTTPException

from app.schemas.purchases import PurchaseCreate
from app.services.purchase_gl import policy_for_purchase, validate_request
from app.services.posting_service import request_hash


class PurchasePlanTests(unittest.TestCase):
    def payload(self, **changes):
        return PurchaseCreate(vendor_party_id=uuid4(), receipt_type="SERVICE", idempotency_key="service-key",
                              bill_number="SUP-GL-1",
                              purchase_gl_service_attestation=True,
                              lines=[{"description": "Consulting", "quantity": "1", "rate": "10.01"}], **changes)

    def test_disabled_explicit_inputs_and_missing_migration_keep_legacy_safe(self):
        class DB:
            def execute(self, *args):
                raise AssertionError("Unexpected DB access")
        p = self.payload()
        with patch.dict(os.environ, {"TENALI_PURCHASE_GL_ENABLED": ""}):
            for value in (True, False, None):
                p.purchase_gl_service_attestation = value
                with self.subTest(value=value), self.assertRaises(HTTPException) as error:
                    policy_for_purchase(DB(), uuid4(), p)
                self.assertEqual(error.exception.status_code, 422)
            p = PurchaseCreate(**p.model_dump(exclude={"purchase_gl_service_attestation"}))
            missing = Mock()
            missing.execute.return_value.scalar.return_value = None
            self.assertIsNone(policy_for_purchase(missing, uuid4(), p))
            self.assertNotIn("purchase_gl_service_attestation", p.model_dump(mode="json"))
            original = request_hash(p)
            p.purchase_gl_service_attestation = True
            self.assertNotEqual(original, request_hash(p))

    def test_missing_active_policy_is_not_silently_treated_as_legacy(self):
        company = uuid4()
        db = Mock()
        db.info = {"tenant_context": {"company_id": str(company), "user_id": str(uuid4()), "role": "owner"}}
        db.execute.return_value.scalar.return_value = "purchase_gl_policies"
        db.execute.return_value.scalar_one.return_value = "read committed"
        db.execute.return_value.mappings.return_value.first.return_value = None
        with patch.dict(os.environ, {"TENALI_PURCHASE_GL_ENABLED": "true"}), self.assertRaises(HTTPException) as error:
            policy_for_purchase(db, company, self.payload())
        self.assertEqual(error.exception.status_code, 422)
        self.assertIn("active tenant-approved", error.exception.detail)

    def test_active_policy_blocks_unreviewed_requests_even_when_flag_is_off(self):
        payload = PurchaseCreate(**self.payload().model_dump(exclude={"purchase_gl_service_attestation"}))
        db = Mock()
        db.execute.return_value.scalar.return_value = 1
        with patch.dict(os.environ, {"TENALI_PURCHASE_GL_ENABLED": ""}), self.assertRaises(HTTPException) as error:
            policy_for_purchase(db, uuid4(), payload)
        self.assertEqual(error.exception.status_code, 422)
        self.assertIn("Active purchase policy", error.exception.detail)

    def test_inactive_policy_keeps_unreviewed_requests_on_legacy_path(self):
        payload = PurchaseCreate(**self.payload().model_dump(exclude={"purchase_gl_service_attestation"}))
        db = Mock()
        relation, inactive = Mock(), Mock()
        relation.scalar.return_value = "purchase_gl_policies"
        inactive.scalar.return_value = None
        db.execute.side_effect = [relation, inactive]
        with patch.dict(os.environ, {"TENALI_PURCHASE_GL_ENABLED": ""}):
            self.assertIsNone(policy_for_purchase(db, uuid4(), payload))

    def test_reviewed_zero_tax_service_only(self):
        validate_request(self.payload())
        for field, value in (("amount_paid", 1), ("received_now", True), ("receipt_type", "PRODUCT"),
                             ("account_id", uuid4()), ("payment_mode", "bank"), ("idempotency_key", None)):
            p = self.payload()
            setattr(p, field, value)
            with self.subTest(field=field), self.assertRaises(HTTPException):
                validate_request(p)
        for field, value in (("product_id", uuid4()), ("variant_id", uuid4()), ("new_product", True), ("gst_rate", 18)):
            p = self.payload()
            setattr(p.lines[0], field, value)
            with self.subTest(field=field), self.assertRaises(HTTPException):
                validate_request(p)

    def test_reviewed_gst_components_remain_unsupported(self):
        for treatment in ("recoverable_input_tax", "nonrecoverable_cost"):
            p = self.payload(gst_review={"treatment": treatment, "cgst": "9", "sgst": "9", "igst": "0"})
            with self.subTest(treatment=treatment), self.assertRaises(HTTPException):
                validate_request(p)


if __name__ == "__main__":
    unittest.main()
