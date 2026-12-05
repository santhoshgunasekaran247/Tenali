import unittest
from unittest.mock import MagicMock, patch

from fastapi import HTTPException

from app.services import books_setup


def company_row(active=False, started=None):
    return {"cash_gl_active": active, "books_started_at": started}


@patch.object(books_setup, "self_serve_enabled", return_value=True)
@patch.object(books_setup.cash_gl, "available", return_value=True)
class AssertBooksOpenTests(unittest.TestCase):
    def guard(self, row, trading=False):
        db = MagicMock()
        db.execute.return_value.scalar.return_value = trading
        with patch.object(books_setup, "_company", return_value=row):
            books_setup.assert_books_open(db, "company-1", "sale")

    def test_new_company_with_books_closed_is_blocked(self, *_):
        with self.assertRaises(HTTPException) as caught:
            self.guard(company_row())
        self.assertEqual(caught.exception.status_code, 409)
        self.assertIn("Open the books before the first sale", caught.exception.detail)

    def test_open_or_started_books_and_trading_companies_pass(self, *_):
        self.guard(company_row(active=True))
        self.guard(company_row(started="2025-01-01"))
        self.guard(company_row(), trading=True)

    def test_guard_is_off_when_books_feature_unavailable(self, available, _):
        available.return_value = False
        self.guard(company_row())


if __name__ == "__main__":
    unittest.main()
