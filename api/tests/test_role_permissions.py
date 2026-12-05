import unittest
from unittest.mock import MagicMock

from fastapi import HTTPException

from app.services import role_permissions
from app.services.payment_accounts import channel_for, resolve_payment_account

MENUS = [
    {"menu_key": "dashboard", "module": None, "admin_only": False, "operations": ["view"]},
    {"menu_key": "sales", "module": "billing", "admin_only": False, "operations": ["view", "create", "update", "delete"]},
    {"menu_key": "purchases", "module": "purchases", "admin_only": False, "operations": ["view", "create", "update", "delete"]},
    {"menu_key": "team", "module": None, "admin_only": True, "operations": ["view", "create", "update", "delete"]},
]


class OperationTests(unittest.TestCase):
    def test_actions_map_to_view_add_edit_delete(self):
        cases = {
            ("POST", "/billing/invoices"): "create",
            ("POST", "/billing/invoices/0b6c2f43-9a0e-4c43-8d0e-7f1a3c9b2e11/cancel"): "delete",
            ("POST", "/accounts/transactions/0b6c2f43-9a0e-4c43-8d0e-7f1a3c9b2e11/reverse"): "delete",
            ("POST", "/purchases/requests/0b6c2f43-9a0e-4c43-8d0e-7f1a3c9b2e11/decision"): "update",
            ("POST", "/purchases/0b6c2f43-9a0e-4c43-8d0e-7f1a3c9b2e11/payments"): "create",
            ("PATCH", "/parties/0b6c2f43-9a0e-4c43-8d0e-7f1a3c9b2e11"): "update",
            ("DELETE", "/inventory/products/0b6c2f43-9a0e-4c43-8d0e-7f1a3c9b2e11"): "delete",
        }
        for (method, path), expected in cases.items():
            with self.subTest(path=path):
                self.assertEqual(role_permissions.operation_for(method, path), expected)


class WriteCheckTests(unittest.TestCase):
    def identity(self, **permissions):
        return {"role": "staff", "role_name": "Sales", "permissions": permissions}

    def test_sales_role_can_bill_but_not_cancel_or_buy(self):
        sales = self.identity(sales={"view": True, "create": True, "update": True, "delete": False})
        role_permissions.check_write(sales, "/billing/invoices", "POST")
        role_permissions.check_write(sales, "/general-ledger/product-sales", "POST")
        with self.assertRaises(HTTPException) as cancelled:
            role_permissions.check_write(sales, "/billing/invoices/0b6c2f43-9a0e-4c43-8d0e-7f1a3c9b2e11/cancel", "POST")
        self.assertEqual(cancelled.exception.status_code, 403)
        with self.assertRaises(HTTPException):
            role_permissions.check_write(sales, "/purchases", "POST")

    def test_longest_prefix_decides_and_admins_are_never_blocked(self):
        purchase = self.identity(purchases={"view": True, "create": True, "update": False, "delete": False})
        with self.assertRaises(HTTPException):
            role_permissions.check_write(purchase, "/purchases/requests", "POST")
        role_permissions.check_write({"role": "admin", "permissions": {}}, "/purchases/requests", "POST")
        role_permissions.check_write(purchase, "/ai/conversations", "POST")

    def test_store_requests_do_not_open_purchase_bills(self):
        sales = self.identity(purchase_requests={"view": True, "create": True, "update": False, "delete": False})
        role_permissions.check_write(sales, "/purchases/requests", "GET")
        for path in ("/purchases", "/purchases/reports/ap-aging/export"):
            with self.subTest(path=path), self.assertRaises(HTTPException):
                role_permissions.check_write(sales, path, "GET")
        role_permissions.check_write(self.identity(purchases={"view": True}), "/purchases", "GET")
        role_permissions.check_write({"role": "staff", "modules": None}, "/purchases", "GET")


class AttachTests(unittest.TestCase):
    def setUp(self):
        role_permissions._menu_cache = MENUS

    def tearDown(self):
        role_permissions._menu_cache = None

    def test_old_staff_keep_module_access_and_viewers_read_only(self):
        staff = role_permissions.attach(MagicMock(), {"role": "staff", "modules": ["billing"]})
        self.assertTrue(staff["permissions"]["sales"]["delete"])
        self.assertNotIn("purchases", staff["permissions"])
        self.assertNotIn("team", staff["permissions"])
        viewer = role_permissions.attach(MagicMock(), {"role": "viewer", "modules": None})
        self.assertEqual(viewer["permissions"]["purchases"], {"view": True, "create": False, "update": False, "delete": False})

    def test_assigned_role_drives_permissions_and_modules(self):
        db = MagicMock()
        db.execute.return_value.mappings.return_value = [
            {"menu_key": "sales", "can_view": True, "can_create": True, "can_update": False, "can_delete": False},
            {"menu_key": "team", "can_view": True, "can_create": True, "can_update": True, "can_delete": True},
        ]
        member = role_permissions.attach(db, {"role": "staff", "company_id": "c", "access_role_id": "r", "modules": None})
        self.assertEqual(set(member["permissions"]), {"sales"})
        self.assertEqual(member["modules"], ["billing"])


class PaymentAccountTests(unittest.TestCase):
    def test_payment_method_picks_store_account(self):
        db = MagicMock()
        db.execute.return_value.first.return_value = ("acc-upi",)
        self.assertEqual(resolve_payment_account(db, "c", "s", "UPI"), "acc-upi")
        self.assertEqual(db.execute.call_args.args[1]["channel"], "upi")
        self.assertEqual(channel_for("bank_transfer"), "bank")

    def test_missing_account_explains_what_to_do(self):
        db = MagicMock()
        db.execute.return_value.first.return_value = None
        with self.assertRaises(HTTPException) as missing:
            resolve_payment_account(db, "c", "s", "card")
        self.assertIn("card machine", missing.exception.detail)


if __name__ == "__main__":
    unittest.main()
