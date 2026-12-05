import unittest
from types import SimpleNamespace

from fastapi import HTTPException

from app.api.routes.general_ledger import _authorize
from app.services.access import ACCOUNTANT_MODULES, allowed_stores, check_module, is_super
from app.services.tenant_security import MemberCreate


class AccountantRoleAccessTests(unittest.TestCase):
    def setUp(self):
        self.identity = {
            "role": "accountant",
            "company_id": "company",
            "user_id": "accountant",
            "store_ids": None,
            "modules": list(ACCOUNTANT_MODULES),
        }
        self.request = SimpleNamespace(state=SimpleNamespace(tenant=self.identity))

    def test_accountant_is_not_admin_and_has_only_finance_modules_by_default(self):
        self.assertFalse(is_super(self.identity))
        self.assertIsNone(allowed_stores(self.identity))
        check_module(self.identity, "/accounts")
        check_module(self.identity, "/purchases")
        check_module(self.identity, "/reports")
        with self.assertRaises(HTTPException) as failure:
            check_module(self.identity, "/billing")
        self.assertEqual(failure.exception.status_code, 403)

    def test_general_ledger_accounting_writes_are_separate_from_admin_writes(self):
        self.assertEqual(_authorize(self.request), self.identity)
        self.assertEqual(_authorize(self.request, write=True, accounting_write=True), self.identity)
        with self.assertRaises(HTTPException) as failure:
            _authorize(self.request, write=True)
        self.assertEqual(failure.exception.status_code, 403)

    def test_member_input_accepts_accountant_but_not_owner_assignment(self):
        member = MemberCreate(
            display_name="Ledger accountant",
            email="accountant@example.test",
            password="long-enough-password",
            role="accountant",
        )
        self.assertEqual(member.role, "accountant")
        with self.assertRaises(ValueError):
            MemberCreate(
                display_name="Workspace owner",
                email="owner2@example.test",
                password="long-enough-password",
                role="owner",
            )

    def test_purchase_dependencies_are_readable_without_master_data_write_access(self):
        for path in ("/parties", "/masters/hsn", "/inventory/products"):
            check_module(self.identity, path, method="GET")
            check_module({"role": "staff", "modules": ["billing"]}, path, method="GET")
            check_module({"role": "staff", "modules": ["purchases"]}, path, method="GET")
            for identity, method in ((self.identity, "POST"),
                                     ({**self.identity, "modules": ["reports"]}, "GET"),
                                     ({"role": "staff", "modules": ["reports", "settlements"]}, "GET")):
                with self.subTest(path=path, method=method), self.assertRaises(HTTPException):
                    check_module(identity, path, method=method)


    def test_counter_staff_can_list_payment_accounts_but_nothing_else_in_accounts(self):
        staff = {"role": "staff", "store_ids": ["store-a"], "modules": ["billing"]}
        check_module(staff, "/accounts", method="GET")
        for path, method in (("/accounts", "POST"), ("/accounts/tally", "GET"), ("/accounts/transactions", "GET")):
            with self.subTest(path=path, method=method), self.assertRaises(HTTPException):
                check_module(staff, path, method=method)
        with self.assertRaises(HTTPException):
            check_module({**staff, "modules": ["inventory"]}, "/accounts", method="GET")