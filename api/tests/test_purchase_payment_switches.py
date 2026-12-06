import os
import unittest
from unittest.mock import MagicMock, patch

from fastapi import HTTPException

from app.services import purchase_gst_test_guard as guard

COMPANY = "00000000-0000-0000-0000-000000000001"
FLAGS = ("TENALI_TEST_PURCHASE_GST_ENABLED", "TENALI_TEST_PURCHASE_GST_PAYMENTS_ENABLED")


def tenant_db():
    db = MagicMock()
    db.info = {"tenant_context": {"company_id": COMPANY}}
    db.execute.return_value.scalar_one.side_effect = [True, "read committed", True]
    return db


@patch("app.services.cash_gl.available", return_value=True)
@patch.object(guard.books_access, "allowed", return_value=True)
class SupplierPaymentSwitchTests(unittest.TestCase):
    def test_workspace_that_opened_its_books_can_pay_suppliers_without_test_switches(self, *_):
        with patch.dict(os.environ, {flag: "" for flag in FLAGS}), \
                patch.object(guard.books_access, "self_serve_company", return_value=True):
            guard.require_payment_authorized(tenant_db(), COMPANY)

    def test_other_workspaces_still_need_the_switches(self, *_):
        with patch.dict(os.environ, {flag: "" for flag in FLAGS}), \
                patch.object(guard.books_access, "self_serve_company", return_value=False):
            with self.assertRaises(HTTPException) as caught:
                guard.require_payment_authorized(tenant_db(), COMPANY)
        self.assertEqual(caught.exception.status_code, 422)


if __name__ == "__main__":
    unittest.main()
