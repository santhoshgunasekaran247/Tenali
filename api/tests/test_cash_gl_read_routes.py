import importlib.util
from pathlib import Path
import sys
from types import ModuleType
import unittest
from unittest.mock import Mock, patch
from uuid import UUID

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.services import cash_gl

COMPANY = UUID(int=1)
LEDGER = UUID(int=2)


class CashGLReadRouteTests(unittest.TestCase):
    def setUp(self):
        dependency = ModuleType("app.dependencies")
        dependency.get_db = lambda: None
        path = Path(__file__).parents[1] / "app" / "api" / "routes" / "cash_gl.py"
        spec = importlib.util.spec_from_file_location("cash_gl_read_route_test", path)
        route = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {"app.dependencies": dependency}):
            spec.loader.exec_module(route)
        self.db = Mock()
        self.db.info = {"tenant_context": {"company_id": str(COMPANY), "role": "staff", "modules": ["accounts"]}}
        app = FastAPI()
        app.include_router(route.router, prefix="/accounts")
        app.dependency_overrides[dependency.get_db] = lambda: self.db
        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    def test_staff_get_minimal_choices_without_admin_configuration(self):
        self.db.execute.return_value.scalar_one.return_value = True
        self.db.execute.return_value.mappings.return_value.all.return_value = [
            {"id": LEDGER, "code": "500", "name": "Rent", "account_type": "expense"}]
        with patch.object(cash_gl, "available", return_value=True):
            status = self.client.get("/accounts/cash-gl/activation-status")
            choices = self.client.get("/accounts/cash-gl/counterparts")
            config = self.client.get("/accounts/cash-gl")
        self.assertEqual(status.json(), {"active": True})
        self.assertEqual(choices.json(), {"items": [{"id": str(LEDGER), "code": "500", "name": "Rent",
                                                     "account_type": "expense"}]})
        self.assertEqual(config.status_code, 403)

    def test_disabled_endpoints_return_404_without_queries(self):
        with patch.object(cash_gl, "available", return_value=False):
            for path in ("/accounts/cash-gl/activation-status", "/accounts/cash-gl/counterparts"):
                self.assertEqual(self.client.get(path).status_code, 404)
        self.db.execute.assert_not_called()


if __name__ == "__main__":
    unittest.main()
