import hashlib
import os
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from fastapi import HTTPException

from app.schemas.billing import InvoiceCreate
from app.services.billing_service import BillingService
from app.services.posting_service import request_hash
from app.services.sales_gl import policy_for_invoice


class SalesServiceTests(unittest.TestCase):
    def setUp(self):
        lock = patch("app.services.billing_service.lock_period_for_write")
        lock.start()
        self.addCleanup(lock.stop)

    def test_flag_off_does_not_query_database(self):
        db = Mock()
        with patch.dict(os.environ, {"TENALI_SALES_GL_ENABLED": ""}):
            self.assertIsNone(policy_for_invoice(db, uuid4()))
        db.execute.assert_not_called()

    def test_enabled_unmigrated_database_fails_closed(self):
        db = Mock()
        db.execute.return_value.scalar.return_value = None
        with patch.dict(os.environ, {"TENALI_SALES_GL_ENABLED": "true"}), self.assertRaises(HTTPException) as error:
            policy_for_invoice(db, uuid4())
        self.assertEqual(error.exception.status_code, 503)
        self.assertIn("migration 074", error.exception.detail)
        self.assertEqual(db.execute.call_count, 1)

    def test_unattested_invoice_preserves_old_submission_hash(self):
        payload = InvoiceCreate(customer_party_id=uuid4(), idempotency_key="test-key-0001")
        previous = payload.model_dump_json(exclude={"sales_gl_service_attestation"})
        self.assertEqual(request_hash(payload), hashlib.sha256(previous.encode()).hexdigest())
        self.assertNotEqual(request_hash(payload), request_hash(payload.model_copy(update={"sales_gl_service_attestation": True})))

    def test_supplied_attestation_rejected_when_flag_is_off_even_on_replay(self):
        company = str(uuid4())
        for value in (True, False, None):
            for cached in (None, {"id": str(uuid4())}):
                db = Mock()
                payload = InvoiceCreate(customer_party_id=uuid4(), sales_gl_service_attestation=value)
                with self.subTest(value=value, cached=cached), \
                     patch.dict(os.environ, {"TENALI_SALES_GL_ENABLED": "false"}), \
                     patch.object(BillingService, "_ensure_tables"), \
                     patch("app.services.billing_service.replay_posting", return_value=cached), \
                     self.assertRaises(HTTPException) as error:
                    BillingService(db).create_invoice(company, payload)
                self.assertEqual(error.exception.status_code, 422)
                db.execute.assert_not_called()

    def test_supplied_attestation_rejected_without_active_policy(self):
        company = str(uuid4())
        for value in (True, False, None):
            db = Mock()
            db.info = {"tenant_context": {"company_id": company}}
            relation, policy = Mock(), Mock()
            relation.scalar.return_value = "sales_gl_policies"
            policy.mappings.return_value.first.return_value = None
            db.execute.side_effect = [relation, policy]
            payload = InvoiceCreate(customer_party_id=uuid4(), sales_gl_service_attestation=value)
            with self.subTest(value=value), patch.dict(os.environ, {"TENALI_SALES_GL_ENABLED": "true"}), \
                 patch.object(BillingService, "_ensure_tables"), \
                 patch("app.services.billing_service.replay_posting", return_value=None), \
                 self.assertRaises(HTTPException) as error:
                BillingService(db).create_invoice(company, payload)
            self.assertEqual(error.exception.status_code, 422)
            self.assertEqual(db.execute.call_count, 2)

    def test_invoice_creation_fails_before_customer_lookup_when_migration_missing(self):
        db = Mock()
        db.execute.return_value.scalar.return_value = None
        payload = InvoiceCreate(customer_party_id=uuid4())
        with patch.dict(os.environ, {"TENALI_SALES_GL_ENABLED": "true"}), \
             patch.object(BillingService, "_ensure_tables"), \
             patch("app.services.billing_service.replay_posting", return_value=None), \
             self.assertRaises(HTTPException) as error:
            BillingService(db).create_invoice(str(uuid4()), payload)
        self.assertEqual(error.exception.status_code, 503)
        self.assertEqual(db.execute.call_count, 1)

    def test_omitted_attestation_preserves_disabled_replay(self):
        company = str(uuid4())
        db = Mock()
        payload = InvoiceCreate(customer_party_id=uuid4())
        cached = {"id": str(uuid4())}
        with patch.dict(os.environ, {"TENALI_SALES_GL_ENABLED": "false"}), \
             patch.object(BillingService, "_ensure_tables"), \
             patch("app.services.billing_service.replay_posting", return_value=cached):
            self.assertEqual(BillingService(db).create_invoice(company, payload), cached)
        db.execute.assert_not_called()

    def test_omitted_attestation_reaches_existing_invoice_validation(self):
        db = Mock()
        db.execute.return_value.scalar.return_value = None
        db.execute.return_value.mappings.return_value.first.return_value = None
        payload = InvoiceCreate(customer_party_id=uuid4())
        with patch.dict(os.environ, {"TENALI_SALES_GL_ENABLED": "false"}), \
             patch.object(BillingService, "_ensure_tables"), \
             patch("app.services.billing_service.replay_posting", return_value=None), \
             self.assertRaises(HTTPException) as error:
            BillingService(db).create_invoice(str(uuid4()), payload)
        self.assertEqual(error.exception.status_code, 404)
        self.assertEqual(db.execute.call_count, 2)

    def test_attested_replay_requires_previously_linked_voucher(self):
        company = str(uuid4())
        payload = InvoiceCreate(customer_party_id=uuid4(), sales_gl_service_attestation=True)
        cached = {"id": str(uuid4())}
        for voucher in (None, uuid4()):
            db = Mock()
            db.execute.return_value.scalar_one_or_none.return_value = voucher
            with self.subTest(voucher=voucher), patch.object(BillingService, "_ensure_tables"), \
                 patch("app.services.billing_service.replay_posting", return_value=cached), \
                 patch("app.services.billing_service.sales_gl.policy_for_invoice", return_value=object()):
                if voucher is None:
                    with self.assertRaises(HTTPException) as error:
                        BillingService(db).create_invoice(company, payload)
                    self.assertEqual(error.exception.status_code, 409)
                else:
                    self.assertEqual(BillingService(db).create_invoice(company, payload), cached)
