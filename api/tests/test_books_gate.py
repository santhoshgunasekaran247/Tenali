import unittest
from unittest.mock import MagicMock, patch

from fastapi import HTTPException

from app.services import books_setup

COMPANY = "00000000-0000-0000-0000-000000000001"
USER = "00000000-0000-0000-0000-000000000002"


def tenant_db(platform_allowed):
    db = MagicMock()
    db.info = {"tenant_context": {"role": "owner", "company_id": COMPANY, "user_id": USER}}
    db.execute.return_value.scalar.return_value = platform_allowed
    return db


@patch.object(books_setup, "authorize_scoped_reviewer")
@patch.object(books_setup, "self_serve_enabled", return_value=True)
@patch.object(books_setup.cash_gl, "available", return_value=True)
class BooksPlatformGateTests(unittest.TestCase):
    def test_sales_and_purchases_no_longer_wait_for_the_books(self, *_):
        self.assertFalse(hasattr(books_setup, "assert_books_open"))

    def test_platform_can_keep_books_closed_for_a_workspace(self, *_):
        with patch.object(books_setup, "_company", return_value={"cash_gl_active": False}):
            with self.assertRaises(HTTPException) as caught:
                books_setup._identity(tenant_db(False))
        self.assertEqual(caught.exception.status_code, 403)
        self.assertIn("Request the books", caught.exception.detail)

    def test_allowed_or_missing_control_and_books_already_on_pass(self, *_):
        for allowed, books_on in ((True, False), (None, False), (False, True)):
            with self.subTest(allowed=allowed, books_on=books_on), \
                    patch.object(books_setup, "_company", return_value={"cash_gl_active": books_on}):
                self.assertEqual(books_setup._identity(tenant_db(allowed))[0], COMPANY)


@patch.object(books_setup, "status", return_value={"mode": "chosen"})
@patch.object(books_setup, "record_mode")
@patch.object(books_setup, "self_serve_enabled", return_value=True)
@patch.object(books_setup.cash_gl, "available", return_value=True)
class AccountingModeChoiceTests(unittest.TestCase):
    def test_owner_records_simple_or_books_once_before_the_first_entry(self, _available, _self_serve, record, _status):
        for mode in ("simple", "books"):
            with self.subTest(mode=mode), patch.object(books_setup, "_company", return_value={"cash_gl_active": False}):
                self.assertEqual(books_setup.choose_mode(tenant_db(True), mode), {"mode": "chosen"})
                record.assert_called_with(unittest.mock.ANY, COMPANY, mode, USER)

    def test_simple_is_refused_while_the_books_are_on_and_books_need_platform_permission(self, _a, _s, record, _st):
        with patch.object(books_setup, "_company", return_value={"cash_gl_active": True}):
            with self.assertRaises(HTTPException) as on:
                books_setup.choose_mode(tenant_db(True), "simple")
        with patch.object(books_setup, "_company", return_value={"cash_gl_active": False}):
            with self.assertRaises(HTTPException) as closed:
                books_setup.choose_mode(tenant_db(False), "books")
        self.assertEqual((on.exception.status_code, closed.exception.status_code), (409, 403))
        record.assert_not_called()

    def test_only_owner_or_admin_can_choose(self, _a, _s, record, _st):
        db = tenant_db(True)
        db.info["tenant_context"]["role"] = "staff"
        with self.assertRaises(HTTPException) as caught:
            books_setup.choose_mode(db, "simple")
        self.assertEqual(caught.exception.status_code, 403)
        record.assert_not_called()


if __name__ == "__main__":
    unittest.main()
