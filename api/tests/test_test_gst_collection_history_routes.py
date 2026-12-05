from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from app.api.routes import collections


class TestGstCollectionHistoryRoutes(TestCase):
    def test_requires_accounts_access_and_preserves_receivable_and_cursor(self):
        app = FastAPI()
        app.include_router(collections.router)
        app.dependency_overrides[collections.get_db] = lambda: object()
        company, receivable = str(uuid4()), str(uuid4())
        identity = {"company_id": company, "role": "staff", "modules": ["receivables"]}

        @app.middleware("http")
        async def tenant(request: Request, call_next):
            request.state.tenant = identity
            return await call_next(request)

        client = TestClient(app)
        path = f"/receivables/{receivable}/test-gst-collections"
        with patch.object(collections, "CollectionsService") as service:
            response = client.get(path)
            self.assertEqual(response.status_code, 403)
            service.assert_not_called()
            identity["modules"] = ["accounts"]
            self.assertEqual(client.get(path).status_code, 403)
            service.assert_not_called()
            identity["modules"] = ["receivables"]
            identity["modules"].append("accounts")
            service.return_value.list_test_gst_collections.return_value = {"items": [], "next_cursor": None}
            response = client.get(path, params={"page_size": 5, "cursor": "cursor"})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json(), {"items": [], "next_cursor": None})
            service.return_value.list_test_gst_collections.assert_called_once_with(receivable, company, 5, "cursor")
            self.assertEqual(client.get(path, params={"page_size": 101}).status_code, 422)
