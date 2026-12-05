import os
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.routes.borrowing_gl_review import config_router, router
from app.dependencies import get_db


class ReviewRoutesTests(unittest.TestCase):
    def setUp(self):
        class NoDatabase:
            info = {"tenant_context": {"company_id": str(uuid4()), "user_id": str(uuid4()), "role": "owner"}}
            rolled_back = False

            def execute(self, *args, **kwargs):
                raise AssertionError("Unexpected database access")

            def rollback(self):
                self.rolled_back = True

        self.db = NoDatabase()
        app = FastAPI()
        app.include_router(router, prefix="/settlements")
        app.include_router(config_router, prefix="/settlements")
        app.dependency_overrides[get_db] = lambda: self.db
        self.client = TestClient(app)

    def test_feature_off_returns_404_without_database_access(self):
        with patch.dict(os.environ, {"TENALI_BORROWING_GL_REVIEW_ENABLED": ""}):
            self.assertEqual(self.client.get("/settlements/borrowings/gl-reviews").status_code, 404)
            response = self.client.post("/settlements/borrowings/gl-reviews", json={
                "party_id": str(uuid4()), "ledger_account_id": str(uuid4()),
                "side": "liability", "notes": "Review only",
            })
            self.assertEqual(response.status_code, 404)
            self.assertTrue(self.db.rolled_back)
            self.assertEqual(self.client.get("/settlements/borrowings/gl").status_code, 404)

    def test_non_admin_cannot_review_even_when_flag_enabled(self):
        self.db.info = {"tenant_context": {"company_id": str(uuid4()), "user_id": str(uuid4()), "role": "staff"}}
        with patch.dict(os.environ, {"TENALI_BORROWING_GL_REVIEW_ENABLED": "true"}):
            self.assertEqual(self.client.get("/settlements/borrowings/gl-reviews").status_code, 403)

    def test_review_status_reports_actual_feature_state(self):
        with patch("app.api.routes.borrowing_gl_review.borrowing_gl_review.list_reviews", return_value=[]), \
             patch("app.api.routes.borrowing_gl_review.borrowing_gl.active", return_value=True):
            response = self.client.get("/settlements/borrowings/gl-reviews")
        self.assertEqual(response.json(), {"items": [], "posting_available": True})


if __name__ == "__main__":
    unittest.main()
