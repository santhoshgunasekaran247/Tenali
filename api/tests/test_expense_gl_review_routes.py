import os
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.routes.expense_gl_review import router
from app.dependencies import get_db


class ExpenseGLReviewRoutesTests(unittest.TestCase):
    def setUp(self):
        class NoDatabase:
            info = {"tenant_context": {"company_id": str(uuid4()), "user_id": str(uuid4()), "role": "owner"}}

            def execute(self, *args, **kwargs):
                raise AssertionError("Unexpected database access")

            def rollback(self):
                pass

        self.db = NoDatabase()
        app = FastAPI()
        app.include_router(router, prefix="/accounts")
        app.dependency_overrides[get_db] = lambda: self.db
        self.client = TestClient(app)

    def test_feature_off_never_reads_new_tables_and_has_no_activation(self):
        with patch.dict(os.environ, {"TENALI_EXPENSE_GL_REVIEW_ENABLED": "",
                                     "TENALI_GENERAL_LEDGER_ENABLED": "", "TENALI_CASH_GL_ENABLED": ""}):
            self.assertEqual(self.client.get("/accounts/expense-gl/review").status_code, 404)
            self.assertEqual(self.client.post("/accounts/expense-gl/review/categories", json={
                "category": "Rent", "ledger_account_id": str(uuid4()), "notes": "Explicit",
            }).status_code, 404)
            self.assertEqual(self.client.post("/accounts/expense-gl/review/activate", json={}).status_code, 404)
            self.assertEqual(self.client.post(
                f"/accounts/expense-gl/review/drafts/{uuid4()}/post").status_code, 404)
            self.assertEqual(self.client.get("/accounts/expense-gl/review/drafts").status_code, 404)
            self.assertEqual(self.client.get("/accounts/expense-gl/review/drafts?limit=101").status_code, 422)

    def test_draft_requires_explicit_zero_tax_and_category(self):
        payload = {"category": "Rent", "account_id": str(uuid4()), "amount": "10.50",
                   "expense_date": "2026-01-02", "description": "Rent", "idempotency_key": "test-key"}
        self.assertEqual(self.client.post("/accounts/expense-gl/review/drafts", json=payload).status_code, 422)
        payload["zero_tax_confirmation"] = "ZERO TAX"
        payload["category"] = " Rent"
        self.assertEqual(self.client.post("/accounts/expense-gl/review/drafts", json=payload).status_code, 422)


if __name__ == "__main__":
    unittest.main()
