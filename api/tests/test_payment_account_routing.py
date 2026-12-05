import unittest
from unittest.mock import MagicMock
from uuid import uuid4

from fastapi import HTTPException

from app.services.payment_accounts import assert_pay_out_account, deposit_account


def db_returning(value):
    db = MagicMock()
    db.execute.return_value.scalar.return_value = value
    return db


class PayOutAccountTests(unittest.TestCase):
    def test_card_and_upi_collection_accounts_cannot_pay_out(self):
        for channel in ("card", "upi"):
            with self.subTest(channel=channel), self.assertRaises(HTTPException) as raised:
                assert_pay_out_account(db_returning(channel), "company", uuid4())
            self.assertEqual(raised.exception.status_code, 422)

    def test_cash_bank_and_personal_accounts_can_pay_out(self):
        for channel in ("cash", "bank", "other", None):
            with self.subTest(channel=channel):
                assert_pay_out_account(db_returning(channel), "company", uuid4())


class DepositAccountTests(unittest.TestCase):
    def test_upi_money_lands_in_the_linked_bank(self):
        bank = uuid4()
        self.assertEqual(deposit_account(db_returning(bank), "company", uuid4()), str(bank))

    def test_unlinked_accounts_keep_the_money(self):
        upi = uuid4()
        self.assertEqual(deposit_account(db_returning(None), "company", upi), str(upi))

    def test_no_account_means_no_lookup(self):
        db = MagicMock()
        self.assertIsNone(deposit_account(db, "company", None))
        db.execute.assert_not_called()


if __name__ == "__main__":
    unittest.main()
